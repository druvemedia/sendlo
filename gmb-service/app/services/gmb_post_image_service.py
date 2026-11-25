"""GMB-10D: automatic post thumbnail generation — orchestration only.

Runs AFTER a post's text attempt has been generated, validated and
COMMITTED (see `GmbPostGenerationService.generate`). Its contract:

  TEXT SUCCESS + IMAGE FAILURE = the post text stays fully usable, the
  failure is recorded on the same row (`image_status="FAILED"` +
  `image_error_kind`), and nothing here ever raises into the caller.

Flow (`generate_for_attempt`): lock -> resolve generator (else `SKIPPED`) ->
commit `PENDING` -> build the grounded, text-free prompt -> provider chain
(validated source image) -> optional VERIFIED logo -> deterministic
composition -> validate final -> upload to the deterministic per-attempt key
-> commit `SUCCEEDED` + provenance. Google publication is NOT part of this
phase (GMB-10E): nothing here talks to Google or alters any LocalPost payload.

--- GMB-12C: asynchronous interactive images + recovery ---
`schedule_for_attempt` is the generation service's entry point. An instance
built with `defer_remote=True` (the API's) in `remote` mode does NOT call a
provider: it only checks the subject (`NO_SUBJECT` -> `SKIPPED` at once) and
queues the job (`PENDING`, `image_started_at IS NULL`), so the HTTP request
never waits for the provider chain. Every other case (`template` mode, the
series worker, explicit calls) runs inline exactly as before.

Queued jobs are run by `run_image_jobs_once` (driven by the existing
post-series worker loop — no new queue technology, scheduler or container):
  * claim = DB compare-and-swap (`claim_image_job`) that sets
    `image_started_at` (the run's claim token) and increments
    `image_attempt_count`; exactly one worker wins.
  * stale = a run still PENDING after `image_stale_pending_seconds(settings)`
    (>= the chain timeout + lock margin): it belongs to a dead worker and is
    claimed again — at most `GMB_POST_IMAGE_MAX_ATTEMPTS` runs in total (the
    inline series/template run counts as one).
  * exhausted = an open job with all runs used, or older than
    `GMB_POST_IMAGE_JOB_MAX_AGE_SECONDS` -> `FAILED` / `RECOVERY_EXHAUSTED`
    (its deterministic object key is deleted, in case a run uploaded before
    dying).
  * every final write re-reads the row `FOR UPDATE` and is applied only if it
    is still `PENDING` with THIS run's token, so a superseded run can never
    overwrite a newer run's outcome or a SUCCEEDED image.
The image input is grounded in the attempt's own persisted topic identity
(`topic_kind`/`topic_key`/`topic_label`): the generation service passes the
selected service it already has; a worker re-resolves it from the location's
current Google + ACTIVE owner services (one query).

Idempotency / retries:
  * `SUCCEEDED` rows are a no-op — a duplicate call never regenerates, and a
    later failed attempt can never delete a good image (failure paths never
    touch storage).
  * The per-attempt Redis lock (`gmb-post-image:{id}`, the same
    `acquire_idempotency_lock` pattern as post publishing) makes a duplicate
    worker a no-op; a lock-backend outage fails open like publishing does
    (the DB claim token still guards the final write).
  * The object key is deterministic per attempt, so a crash after upload but
    before the DB commit leaves the row `PENDING` and the next run simply
    overwrites the same object — bounded to one object per attempt, never an
    unbounded orphan set. Expired objects are swept by the existing post
    retention worker.
  * No automatic retry loop around the provider chain: the only "retry" inside
    a run is the provider fallback chain (`sendlo_ai.ImageRouter`, one attempt
    per provider, one extra on rejected output) plus, after a provider
    `SAFETY_REFUSAL` only, ONE more call with the scene-only prompt (no people;
    `build_image_prompt(scene_only=True)`), inside the same run's chain-timeout
    budget. Stale recovery re-runs only a run that never finished; a FAILED
    image is final. Image work never regenerates text.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostImageStatus, GmbPostWorkflowStatus
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.ai.post_input import BusinessService
from app.services.gmb_logo_service import ensure_logo_derived
from app.services.image.image_generators import (
    GMBPostImageGenerator,
    ImageGeneratorUnavailable,
    get_image_generator,
)
from app.services.image.image_prompt import SERVICE_TOPIC_KINDS, GMBPostImageInput, build_image_prompt
from app.services.image.image_storage import PostImageStore
from app.services.image.image_validation import ImageValidationError, inspect_image
from app.services.image.logo_processing import STATUS_BACKGROUND_KEPT, STATUS_TRANSPARENT_ORIGINAL
from app.services.image.thumbnail_composer import LogoInput, compose_thumbnail
from app.services.post_topic_selection import OwnerServiceItem, merged_service_candidates
from sendlo_ai import AIErrorKind, ProviderError
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_image")

IMAGE_ORIGIN_AI = "AI_GENERATED"
_LOCK_PREFIX = "gmb-post-image:"

# GMB-12C error kinds (alongside the existing DISABLED / CONFIG_UNAVAILABLE /
# NO_PROVIDER / NO_SUBJECT / INVALID_IMAGE / STORAGE_ERROR / UNEXPECTED and the
# provider `AIErrorKind` values).
RECOVERY_EXHAUSTED = "RECOVERY_EXHAUSTED"
POST_ALREADY_PUBLISHED = "POST_PUBLISHED"
LOCATION_UNAVAILABLE = "LOCATION_UNAVAILABLE"

_REJECTION_KINDS = frozenset({AIErrorKind.VALIDATION_ERROR, AIErrorKind.MALFORMED_OUTPUT})
_PUBLISHED_STATES = frozenset({
    GmbPostWorkflowStatus.PUBLISHED.value,
    GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value,
    GmbPostWorkflowStatus.UNPUBLISHED.value,  # GMB-12H-1: it already went to Google
})
_UNRESOLVED = object()  # "the caller did not say which service was selected"
# Fix A: the scene-only retry after a SAFETY_REFUSAL is attempted only if at
# least this much of the run's chain-timeout budget is left.
_MIN_SAFE_SCENE_SECONDS = 5.0
# GMB-12G-2 statuses whose metadata also describes the normalised ORIGINAL logo.
_ORIGINAL_IS_USABLE = frozenset({STATUS_TRANSPARENT_ORIGINAL, STATUS_BACKGROUND_KEPT})


def image_stale_pending_seconds(settings: Settings) -> int:
    """A started run is stale only after it can no longer be alive: never
    below the chain timeout + the lock TTL margin + a minute."""
    floor = int(settings.gmb_post_image_chain_timeout_seconds) + int(
        settings.gmb_post_publish_lock_ttl_margin_seconds
    ) + 60
    return max(int(settings.gmb_post_image_stale_pending_seconds), floor)


class GmbPostImageService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        store: PostImageStore,
        redis_client,
        generator: GMBPostImageGenerator | None = None,
        defer_remote: bool = False,
    ) -> None:
        self._db = db
        self._settings = settings
        self._store = store
        self._redis = redis_client
        self._generator = generator  # injectable for tests; else resolved per call
        # GMB-12C: True only for the interactive API path.
        self._defer_remote = defer_remote

    @property
    def enabled(self) -> bool:
        return self._settings.gmb_post_image_mode != "off"

    @property
    def defers(self) -> bool:
        return self._defer_remote and self._settings.gmb_post_image_mode == "remote"

    # ------------------------------------------------------------------
    async def schedule_for_attempt(
        self,
        attempt: GmbPostGenerationAttempt,
        *,
        location: GmbLocation,
        context: GmbBusinessContext | None,
        service: BusinessService | None = None,
    ) -> None:
        """GMB-12C entry point after a committed text attempt. Never raises.
        Deferred (API, `remote`): queue only. Otherwise: run inline."""
        if not self.enabled:
            return
        if not self.defers:
            await self.generate_for_attempt(attempt, location=location, context=context, service=service)
            return
        post_id = attempt.id
        try:
            if attempt.image_status == GmbPostImageStatus.SUCCEEDED.value:
                return
            inp = self._image_input(attempt, location=location, context=context, service=service)
            if not inp.has_subject:
                await self._record(attempt, GmbPostImageStatus.SKIPPED, error_kind="NO_SUBJECT")
                return
            attempt.image_status = GmbPostImageStatus.PENDING.value
            attempt.image_origin = IMAGE_ORIGIN_AI
            attempt.image_started_at = None
            attempt.image_error_kind = None
            attempt.image_rejection_reason = None
            await self._db.commit()
            logger.info("gmb_post_image.queued", extra={"post_id": str(post_id)})
        except Exception:  # noqa: BLE001 - an image problem must never break a post
            logger.exception("gmb_post_image.queue_failed", extra={"post_id": str(post_id)})
            await self._safe_record(post_id, GmbPostImageStatus.FAILED, error_kind="UNEXPECTED")

    async def generate_for_attempt(
        self,
        attempt: GmbPostGenerationAttempt,
        *,
        location: GmbLocation,
        context: GmbBusinessContext | None,
        service: BusinessService | None | object = _UNRESOLVED,
    ) -> None:
        """Inline run. Never raises. Feature off -> no-op (row keeps
        `image_status=NULL`, i.e. "no image requested")."""
        if not self.enabled:
            return
        post_id = attempt.id  # captured now: a rollback below would expire the row
        lock_key = f"{_LOCK_PREFIX}{post_id}"
        acquired, backend_ok = await self._acquire_lock(lock_key)
        if not acquired:
            logger.info("gmb_post_image.duplicate_in_flight", extra={"post_id": str(post_id)})
            return
        try:
            await self._run(attempt, location=location, context=context, service=service)
        except Exception:  # noqa: BLE001 - an image problem must never break a post
            logger.exception("gmb_post_image.unexpected_failure", extra={"post_id": str(post_id)})
            await self._safe_record(post_id, GmbPostImageStatus.FAILED, error_kind="UNEXPECTED")
        finally:
            if backend_ok:
                await self._release_lock(lock_key)

    # ------------------------------------------------------------------
    # GMB-12C: worker side
    # ------------------------------------------------------------------
    def _job_window(self, now: datetime) -> dict:
        s = self._settings
        return {
            "stale_before": now - timedelta(seconds=image_stale_pending_seconds(s)),
            "created_after": now - timedelta(seconds=s.gmb_post_image_job_max_age_seconds),
            "max_attempts": s.gmb_post_image_max_attempts,
        }

    async def list_jobs(self, *, exclude_location_ids: set[uuid.UUID] | None = None) -> list[uuid.UUID]:
        return await GmbPostGenerationAttemptRepository(self._db).list_image_jobs(
            **self._job_window(utcnow()), limit=self._settings.gmb_post_image_job_batch_size,
            exclude_location_ids=exclude_location_ids,
        )

    async def fail_exhausted_jobs(self) -> int:
        """Finalize jobs that may not run again. Returns how many."""
        ids = await GmbPostGenerationAttemptRepository(self._db).fail_exhausted_image_jobs(
            **self._job_window(utcnow()), limit=self._settings.gmb_post_image_job_batch_size,
            error_kind=RECOVERY_EXHAUSTED,
        )
        await self._db.commit()
        for post_id in ids:
            # a dead run may have uploaded before dying: never leave that object behind
            try:
                await self._store.delete(key=self._store.key_for(post_id))
            except Exception:  # noqa: BLE001
                logger.warning("gmb_post_image.exhausted_cleanup_failed", extra={"post_id": str(post_id)})
            logger.warning(
                "gmb_post_image.not_generated",
                extra={"post_id": str(post_id), "status": "FAILED", "error_kind": RECOVERY_EXHAUSTED},
            )
        return len(ids)

    async def run_job(self, post_id: uuid.UUID) -> str:
        """Claim and run ONE queued/stale job. Never raises; returns an outcome."""
        lock_key = f"{_LOCK_PREFIX}{post_id}"
        acquired, backend_ok = await self._acquire_lock(lock_key)
        if not acquired:
            return "locked"
        try:
            now = utcnow()
            claimed = await GmbPostGenerationAttemptRepository(self._db).claim_image_job(
                attempt_id=post_id, now=now, **self._job_window(now)
            )
            await self._db.commit()
            if not claimed:
                return "claim_lost"
            attempt = await self._db.get(GmbPostGenerationAttempt, post_id, populate_existing=True)
            if attempt is None:
                return "claim_lost"
            if attempt.workflow_status in _PUBLISHED_STATES:
                # published without the image meanwhile: never pay for an unusable image
                await self._finish(attempt, now, GmbPostImageStatus.SKIPPED, error_kind=POST_ALREADY_PUBLISHED)
                return "skipped"
            location = await GmbLocationRepository(self._db).get_by_id(attempt.gmb_location_id)
            if location is None:
                await self._finish(attempt, now, GmbPostImageStatus.FAILED, error_kind=LOCATION_UNAVAILABLE)
                return "failed"
            context = await BusinessContextRepository(self._db).get_by_location_id(location.id)
            await self._run(attempt, location=location, context=context, service=_UNRESOLVED, token=now)
            # explicit read: a superseded run's rollback expired `attempt`
            status = await self._db.scalar(
                select(GmbPostGenerationAttempt.image_status).where(GmbPostGenerationAttempt.id == post_id)
            )
            return status.lower() if status else "done"
        except Exception:  # noqa: BLE001 - one job must never stop the worker
            logger.exception("gmb_post_image.unexpected_failure", extra={"post_id": str(post_id)})
            await self._safe_record(post_id, GmbPostImageStatus.FAILED, error_kind="UNEXPECTED")
            return "failed"
        finally:
            if backend_ok:
                await self._release_lock(lock_key)

    # ------------------------------------------------------------------
    async def _run(self, attempt, *, location, context, service=_UNRESOLVED, token: datetime | None = None) -> None:
        """One image run. `token=None`: inline (this method starts the run);
        otherwise the worker already claimed it with that token."""
        if attempt.image_status == GmbPostImageStatus.SUCCEEDED.value:
            return  # idempotent: never regenerate or replace a good image

        if service is _UNRESOLVED:
            service = await self._resolve_service(attempt, location)
        inp = self._image_input(attempt, location=location, context=context, service=service)
        if not inp.has_subject:
            await self._finish(attempt, token, GmbPostImageStatus.SKIPPED, error_kind="NO_SUBJECT")
            return

        try:
            generator = self._generator or await get_image_generator(self._settings)
        except ImageGeneratorUnavailable as exc:
            await self._finish(attempt, token, GmbPostImageStatus.SKIPPED, error_kind=exc.reason)
            return

        if token is None:
            token = utcnow()
            attempt.image_status = GmbPostImageStatus.PENDING.value
            attempt.image_started_at = token
            attempt.image_attempt_count = (attempt.image_attempt_count or 0) + 1
            attempt.image_error_kind = None
            attempt.image_rejection_reason = None
            attempt.image_latency_ms = None
            attempt.image_provider_attempts = None
            attempt.image_provider = attempt.image_model = None
        attempt.image_origin = IMAGE_ORIGIN_AI
        await self._db.commit()  # visible before the (slow) provider call
        started = time.monotonic()

        def _elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        scene_only = False
        try:
            try:
                generated = await generator.generate(build_image_prompt(inp))
            except ProviderError as pe:
                if pe.kind is not AIErrorKind.SAFETY_REFUSAL:
                    raise
                # Fix A: exactly ONE more call, with the no-people scene-only prompt.
                generated = await self._generate_scene_only(generator, inp, refusal=pe, started=started,
                                                            post_id=attempt.id)
                scene_only = True
        except ProviderError as pe:
            await self._finish(
                attempt, token, GmbPostImageStatus.FAILED, error_kind=pe.kind.value,
                rejection_reason=(pe.detail or None) if pe.kind in _REJECTION_KINDS else None,
                latency_ms=_elapsed_ms(), provider=pe.provider, model=pe.model,
            )
            return

        s = self._settings
        logo = await self._load_logo(context)
        try:
            inspect_image(
                generated.data, max_bytes=s.gmb_post_image_max_source_bytes,
                min_dimension=s.gmb_post_image_min_dimension, max_dimension=s.gmb_post_image_max_dimension,
            )
            composed = compose_thumbnail(
                generated.data, logo=logo, target_width=s.gmb_post_image_target_width,
                jpeg_quality=s.gmb_post_image_jpeg_quality, max_bytes=s.gmb_post_image_max_bytes,
            )
            inspect_image(
                composed.data, max_bytes=s.gmb_post_image_max_bytes,
                min_dimension=s.gmb_post_image_min_dimension, max_dimension=s.gmb_post_image_max_dimension,
                check_blank=False,
            )
        except ImageValidationError as exc:
            logger.warning("gmb_post_image.rejected", extra={"post_id": str(attempt.id), "reason": exc.reason})
            await self._finish(
                attempt, token, GmbPostImageStatus.FAILED, error_kind="INVALID_IMAGE",
                rejection_reason=exc.reason, latency_ms=_elapsed_ms(),
                provider=generated.provider, model=generated.model,
            )
            return

        key = self._store.key_for(attempt.id)
        try:
            await self._store.upload_thumbnail(key=key, data=composed.data)
        except Exception:  # noqa: BLE001
            logger.warning("gmb_post_image.upload_failed", extra={"post_id": str(attempt.id)})
            await self._finish(
                attempt, token, GmbPostImageStatus.FAILED, error_kind="STORAGE_ERROR", latency_ms=_elapsed_ms(),
                provider=generated.provider, model=generated.model,
            )
            return

        if not await self._still_owned(attempt, token):
            return
        attempt.image_status = GmbPostImageStatus.SUCCEEDED.value
        attempt.image_provider = generated.provider
        attempt.image_model = generated.model
        attempt.image_object_key = key
        attempt.image_content_type = composed.content_type
        attempt.image_width, attempt.image_height = composed.width, composed.height
        attempt.image_size_bytes = len(composed.data)
        attempt.image_logo_applied = composed.logo_applied
        attempt.image_error_kind = None
        attempt.image_rejection_reason = None
        attempt.image_latency_ms = _elapsed_ms()
        attempt.image_provider_attempts = generated.attempts
        attempt.image_generated_at = utcnow()
        await self._db.commit()
        logger.info(
            "gmb_post_image.succeeded",
            extra={
                "post_id": str(attempt.id), "provider": generated.provider, "logo": composed.logo_applied,
                "logo_corner": composed.logo_corner, "logo_treatment": composed.logo_treatment,
                "latency_ms": attempt.image_latency_ms, "provider_attempts": generated.attempts,
                "run": attempt.image_attempt_count, "scene_only": scene_only,
            },
        )

    async def _generate_scene_only(self, generator, inp, *, refusal: ProviderError, started: float, post_id):
        """Fix A: the single retry after a provider `SAFETY_REFUSAL`, with the
        scene-only prompt. Bounded by what is left of this run's chain timeout, so
        the run never outlives the lock TTL or the stale-run threshold. Raises a
        `ProviderError`: the original refusal when there is no time left, a TIMEOUT
        when the retry overruns, or whatever the retry itself raised (a second
        refusal stays `SAFETY_REFUSAL`)."""
        remaining = float(self._settings.gmb_post_image_chain_timeout_seconds) - (time.monotonic() - started)
        if remaining < _MIN_SAFE_SCENE_SECONDS:
            logger.info("gmb_post_image.safety_retry_skipped", extra={"post_id": str(post_id), "reason": "no_time_left"})
            raise refusal
        logger.info("gmb_post_image.safety_retry", extra={"post_id": str(post_id), "provider": refusal.provider})
        try:
            return await asyncio.wait_for(generator.generate(build_image_prompt(inp, scene_only=True)), timeout=remaining)
        except (TimeoutError, asyncio.TimeoutError):  # noqa: UP041
            raise ProviderError(
                AIErrorKind.TIMEOUT, provider=refusal.provider, model=refusal.model, detail="safety retry deadline"
            ) from None

    # ------------------------------------------------------------------
    def _image_input(self, attempt, *, location, context, service: BusinessService | None) -> GMBPostImageInput:
        return GMBPostImageInput.from_grounded(
            topic_kind=attempt.topic_kind,
            topic_label=attempt.topic_label,
            google_category=location.primary_category_name,
            brand_tone=context.brand_tone if context else None,
            service_name=service.name if service else None,
            service_description=service.description if service else None,
        )

    async def _resolve_service(self, attempt, location) -> BusinessService | None:
        """The attempt's selected service as it stands NOW (Google snapshot +
        ACTIVE owner services, the same merged pool topic selection uses).
        Only for service topic kinds; one query; never the whole list."""
        if attempt.topic_kind not in SERVICE_TOPIC_KINDS or not attempt.topic_key:
            return None
        rows = await GmbOwnerServiceRepository(self._db).list_active_for_location(location.id)
        owner = [OwnerServiceItem(name=r.name, description=r.description) for r in rows]
        for c in merged_service_candidates(location.service_items, owner):
            if attempt.topic_key in c.all_keys:
                return BusinessService(name=c.label, description=c.description)
        return None

    async def _still_owned(self, attempt, token: datetime | None) -> bool:
        """Re-read the row FOR UPDATE: this run may write its outcome only if
        the row is still PENDING with this run's claim token."""
        if token is None:
            return True
        post_id = attempt.id  # captured: the rollback below expires the row
        await self._db.refresh(attempt, with_for_update=True)
        if attempt.image_status == GmbPostImageStatus.PENDING.value and attempt.image_started_at == token:
            return True
        await self._db.rollback()
        logger.info("gmb_post_image.claim_superseded", extra={"post_id": str(post_id)})
        return False

    async def _finish(
        self, attempt, token: datetime | None, status: GmbPostImageStatus, *, error_kind: str,
        rejection_reason: str | None = None, latency_ms: int | None = None,
        provider: str | None = None, model: str | None = None,
    ) -> None:
        if not await self._still_owned(attempt, token):
            return
        if status is GmbPostImageStatus.FAILED:
            attempt.image_rejection_reason = rejection_reason[:64] if rejection_reason else None
            attempt.image_latency_ms = latency_ms
            attempt.image_provider = provider or None
            attempt.image_model = model or None
        await self._record(attempt, status, error_kind=error_kind)

    async def _load_logo(self, context: GmbBusinessContext | None) -> LogoInput | None:
        """The VERIFIED brand logo, or `None`. Anything missing, oversized,
        undecodable or of an unsupported format is treated as "no logo" — a logo
        is never invented or substituted.

        GMB-12G-2: a logo stored before 12G-2 is first derived once
        (`ensure_logo_derived`, local and never raising). Then: the derived
        composite-ready cutout -> the normalised original -> no logo. A logo
        problem never fails the image."""
        if not getattr(context, "logo_object_key", None):
            return None
        context, already = await ensure_logo_derived(
            db=self._db, store=self._store, settings=self._settings, context=context
        )
        if context is None:
            return None
        for key, mode in ((context.logo_cutout_object_key, "cutout"), (context.logo_object_key, "original")):
            data = await self._read_logo(key, already.get(key)) if key else None
            if data is not None:
                logger.info("gmb_post_image.logo_selected", extra={
                    "logo_mode": mode, "logo_status": context.logo_processing_status,
                })
                # GMB-12G-3: 12G-2's luminance/content box describe the USABLE logo —
                # the cutout, or the original itself when it is unchanged (transparent
                # original) or was kept. Otherwise the composer measures the pixels.
                trusted = mode == "cutout" or context.logo_processing_status in _ORIGINAL_IS_USABLE
                return LogoInput(
                    data=data,
                    luminance=context.logo_luminance if trusted else None,
                    content_box=context.logo_content_box if trusted else None,
                )
        return None

    async def _read_logo(self, key: str, data: bytes | None = None) -> bytes | None:
        s = self._settings
        if data is None:
            data = await self._store.download_logo(key=key, max_bytes=s.gmb_post_image_logo_max_bytes)
        if not data:
            return None
        try:
            inspect_image(
                data, max_bytes=s.gmb_post_image_logo_max_bytes, min_dimension=16,
                max_dimension=s.gmb_post_image_max_dimension, check_blank=False,
            )
        except ImageValidationError:
            logger.warning("gmb_post_image.logo_invalid", extra={})
            return None
        return data

    async def _record(self, attempt, status: GmbPostImageStatus, *, error_kind: str) -> None:
        attempt.image_status = status.value
        attempt.image_error_kind = error_kind[:32]
        await self._db.commit()
        logger.warning(
            "gmb_post_image.not_generated",
            extra={
                "post_id": str(attempt.id), "status": status.value, "error_kind": error_kind,
                "rejection_reason": attempt.image_rejection_reason, "latency_ms": attempt.image_latency_ms,
            },
        )

    async def _safe_record(self, post_id, status, *, error_kind: str) -> None:
        """Best effort; never overwrites a finished (SUCCEEDED/FAILED/...) image."""
        try:
            await self._db.rollback()
            row = await self._db.get(GmbPostGenerationAttempt, post_id, populate_existing=True)
            if row is not None and row.image_status in (None, GmbPostImageStatus.PENDING.value):
                row.image_status = status.value
                row.image_error_kind = error_kind[:32]
                await self._db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("gmb_post_image.record_failed", extra={"post_id": str(post_id)})

    async def _acquire_lock(self, key: str) -> tuple[bool, bool]:
        ttl = int(self._settings.gmb_post_image_chain_timeout_seconds) + int(
            self._settings.gmb_post_publish_lock_ttl_margin_seconds
        )
        try:
            got = await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001 - fail open, like post publishing
            logger.warning("gmb_post_image.lock_backend_unavailable", extra={"key": key})
            return True, False

    async def _release_lock(self, key: str) -> None:
        try:
            await self._redis.release_idempotency_lock(key)
        except Exception:  # noqa: BLE001
            pass


async def run_image_jobs_once(*, settings: Settings, session_scope, service_factory, exclude_location_ids=None,
                              allow=None) -> int:
    """GMB-12C: one bounded pass over the image job queue — finalize exhausted
    jobs, then claim + run runnable ones with bounded concurrency, ONE DB
    session per job. Driven by the existing post-series worker loop. Returns
    the units of work done (0 = idle)."""
    work = 0
    async with session_scope() as session:
        svc = service_factory(session)
        work += await svc.fail_exhausted_jobs()
        jobs = await svc.list_jobs(exclude_location_ids=exclude_location_ids)

    semaphore = asyncio.Semaphore(settings.gmb_post_image_job_concurrency)

    async def _one(post_id: uuid.UUID) -> str:
        async with semaphore:
            # H1 / M-2: `allow` (the post-series worker's per-owner check) runs right before the image generation;
            # a refused job is left as it is (no claim, no attempt) and reported "locked" so it isn't counted as work.
            if allow is not None and not await allow(post_id):
                return "locked"
            async with session_scope() as session:
                return await service_factory(session).run_job(post_id)

    results = await asyncio.gather(*(_one(j) for j in jobs), return_exceptions=True)
    for post_id, result in zip(jobs, results):
        if isinstance(result, BaseException):
            logger.error("gmb_post_image.job_crashed", extra={"post_id": str(post_id)}, exc_info=result)
            continue
        logger.info("gmb_post_image.job_processed", extra={"post_id": str(post_id), "outcome": result})
        if result not in ("claim_lost", "locked"):
            work += 1
    return work
