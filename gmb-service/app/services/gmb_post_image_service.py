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

Idempotency / retries:
  * `SUCCEEDED` rows are a no-op — a duplicate call never regenerates, and a
    later failed attempt can never delete a good image (failure paths never
    touch storage).
  * The per-attempt Redis lock (`gmb-post-image:{id}`, the same
    `acquire_idempotency_lock` pattern as post publishing) makes a duplicate
    worker a no-op; a lock-backend outage fails open like publishing does.
  * The object key is deterministic per attempt, so a crash after upload but
    before the DB commit leaves the row `PENDING` and the next call simply
    overwrites the same object — bounded to one object per attempt, never an
    unbounded orphan set. Stale `PENDING`/expired objects are swept by the
    existing post retention worker.
  * No automatic retry loop exists: the only "retry" is the provider fallback
    chain (`sendlo_ai.ImageRouter`, one attempt per provider, one extra on
    rejected output). Re-invoking this method is the explicit, bounded retry.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostImageStatus
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.services.image.image_generators import (
    GMBPostImageGenerator,
    ImageGeneratorUnavailable,
    get_image_generator,
)
from app.services.image.image_prompt import GMBPostImageInput, build_image_prompt
from app.services.image.image_storage import PostImageStore
from app.services.image.image_validation import ImageValidationError, inspect_image
from app.services.image.thumbnail_composer import compose_thumbnail
from sendlo_ai import ProviderError
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_image")

IMAGE_ORIGIN_AI = "AI_GENERATED"
_LOCK_PREFIX = "gmb-post-image:"


class GmbPostImageService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        store: PostImageStore,
        redis_client,
        generator: GMBPostImageGenerator | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._store = store
        self._redis = redis_client
        self._generator = generator  # injectable for tests; else resolved per call

    @property
    def enabled(self) -> bool:
        return self._settings.gmb_post_image_mode != "off"

    # ------------------------------------------------------------------
    async def generate_for_attempt(
        self,
        attempt: GmbPostGenerationAttempt,
        *,
        location: GmbLocation,
        context: GmbBusinessContext | None,
    ) -> None:
        """Never raises. Feature off -> no-op (row keeps `image_status=NULL`,
        i.e. "no image requested")."""
        if not self.enabled:
            return
        post_id = attempt.id  # captured now: a rollback below would expire the row
        lock_key = f"{_LOCK_PREFIX}{post_id}"
        acquired, backend_ok = await self._acquire_lock(lock_key)
        if not acquired:
            logger.info("gmb_post_image.duplicate_in_flight", extra={"post_id": str(post_id)})
            return
        try:
            await self._run(attempt, location=location, context=context)
        except Exception:  # noqa: BLE001 - an image problem must never break a post
            logger.exception("gmb_post_image.unexpected_failure", extra={"post_id": str(post_id)})
            await self._safe_record(post_id, GmbPostImageStatus.FAILED, error_kind="UNEXPECTED")
        finally:
            if backend_ok:
                await self._release_lock(lock_key)

    async def _run(self, attempt, *, location, context) -> None:
        if attempt.image_status == GmbPostImageStatus.SUCCEEDED.value:
            return  # idempotent: never regenerate or replace a good image

        inp = GMBPostImageInput.from_grounded(
            topic_label=attempt.topic_label,
            google_category=location.primary_category_name,
            brand_tone=context.brand_tone if context else None,
        )
        if not inp.has_subject:
            await self._record(attempt, GmbPostImageStatus.SKIPPED, error_kind="NO_SUBJECT")
            return

        try:
            generator = self._generator or await get_image_generator(self._settings)
        except ImageGeneratorUnavailable as exc:
            await self._record(attempt, GmbPostImageStatus.SKIPPED, error_kind=exc.reason)
            return

        attempt.image_status = GmbPostImageStatus.PENDING.value
        attempt.image_origin = IMAGE_ORIGIN_AI
        attempt.image_error_kind = None
        await self._db.commit()  # visible before the (slow) provider call

        try:
            generated = await generator.generate(build_image_prompt(inp))
        except ProviderError as pe:
            await self._record(attempt, GmbPostImageStatus.FAILED, error_kind=pe.kind.value)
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
            await self._record(attempt, GmbPostImageStatus.FAILED, error_kind="INVALID_IMAGE")
            return

        key = self._store.key_for(attempt.id)
        try:
            await self._store.upload_thumbnail(key=key, data=composed.data)
        except Exception:  # noqa: BLE001
            logger.warning("gmb_post_image.upload_failed", extra={"post_id": str(attempt.id)})
            await self._record(attempt, GmbPostImageStatus.FAILED, error_kind="STORAGE_ERROR")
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
        attempt.image_generated_at = utcnow()
        await self._db.commit()
        logger.info(
            "gmb_post_image.succeeded",
            extra={"post_id": str(attempt.id), "provider": generated.provider, "logo": composed.logo_applied},
        )

    # ------------------------------------------------------------------
    async def _load_logo(self, context: GmbBusinessContext | None) -> bytes | None:
        """The VERIFIED brand logo, or `None`. Fetched once per generation.
        Anything missing, oversized, undecodable or of an unsupported format
        is treated as "no logo" — a logo is never invented or substituted."""
        key = getattr(context, "logo_object_key", None) if context else None
        if not key:
            return None
        s = self._settings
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
            extra={"post_id": str(attempt.id), "status": status.value, "error_kind": error_kind},
        )

    async def _safe_record(self, post_id, status, *, error_kind: str) -> None:
        try:
            await self._db.rollback()
            row = await self._db.get(GmbPostGenerationAttempt, post_id)
            if row is not None:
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
