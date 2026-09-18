"""AI-COMMON-3: AI-generated Google review reply — generation + persistence
only. NO Google publishing (that stays out of scope for this phase — see
`docs/AI_COMMON_IMPLEMENTATION_PLAN.md`'s AI-COMMON-3 section).

Mirrors review-service's `ReviewGenerationService` (RC-4/AI-1) end to end:
ownership check → automation kill-switch gate → idempotent-unless-regenerate
→ Redis lock for the whole critical section → attempt cap → server-built
input → `self._generator.generate()` (the AI-1-style port, backed by
`sendlo_ai.ProviderRouter` or the template stub) → persist an immutable
append-only attempt row, moving `is_current`.

Concurrency: the whole critical section — cap check → attempt allocation →
provider call → persist → set_current → commit — runs under the Redis
lock `gmb-reply-gen:{review_id}` (a distinct key prefix from review-
service's `review-gen:{session_id}`, per
`docs/AI_COMMON_IMPLEMENTATION_PLAN.md`'s explicit no-collision
requirement). The `uq_gmb_reply_generation_attempts_current` partial-
unique index is the DB backstop if the lock backend is unavailable.

Failure isolation: a FAILED row is persisted and explicitly COMMITTED
before raising, so it survives the 502 (the request session's own later
rollback becomes a no-op) — exactly review-service's documented pattern
(see `ReviewGenerationService._fail`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import asdict

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import AutomationStatus, GmbReplyGenerationStatus
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.services.ai.input import GMBReplyGenerationInput
from app.services.ai.port import GMBReviewReplyGenerator
from sendlo_ai import AIErrorKind, ProviderError, is_retryable_hint
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.reply_generation")


class GmbReplyGenerationService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        redis_client: RedisClient,
        location_repo: GmbLocationRepository,
        review_repo: GmbReviewRepository,
        context_repo: BusinessContextRepository,
        automation_repo: AutomationSettingsRepository,
        attempt_repo: GmbReplyGenerationAttemptRepository,
        generator: GMBReviewReplyGenerator,
    ) -> None:
        self._db = db
        self._settings = settings
        self._redis = redis_client
        self._locations = location_repo
        self._reviews = review_repo
        self._contexts = context_repo
        self._automation = automation_repo
        self._attempts = attempt_repo
        self._generator = generator

    # ------------------------------------------------------------------
    async def _load_owned_review(
        self, *, user_id: uuid.UUID, review_id: uuid.UUID
    ) -> tuple[GmbReview, GmbLocation]:
        review = await self._reviews.get_owned_by_user(review_id=review_id, user_id=user_id)
        if review is None:
            raise NotFoundException("Review not found")
        location = await self._locations.get_owned_by_user(
            location_id=review.gmb_location_id, user_id=user_id
        )
        if location is None:  # pragma: no cover - ownership already implies this exists
            raise NotFoundException("Review not found")
        return review, location

    async def get_status(self, *, user_id: uuid.UUID, review_id: uuid.UUID) -> dict:
        review, _location = await self._load_owned_review(user_id=user_id, review_id=review_id)
        current = await self._attempts.get_current(review.id)
        if current is not None:
            return self._outcome(current)
        return {"status": "none", "reply": None}

    # ------------------------------------------------------------------
    # Generate / regenerate
    # ------------------------------------------------------------------
    async def generate(
        self, *, user_id: uuid.UUID, review_id: uuid.UUID, regenerate: bool
    ) -> dict:
        review, location = await self._load_owned_review(user_id=user_id, review_id=review_id)

        automation = await self._automation.get_or_create_default(location.id)
        if automation.status == AutomationStatus.AUTOMATION_DISABLED:
            raise ConflictException("AI reply generation is disabled for this location")

        # Cheap gate — outside the lock.
        if not regenerate:
            existing = await self._attempts.get_current(review.id)
            if existing is not None:
                return self._outcome(existing)

        # --- serialized critical section ---
        # TTL = chain deadline + an explicit safety margin, same formula as
        # review-service's review-gen lock (see module docstring).
        lock_key = f"gmb-reply-gen:{review.id}"
        lock_ttl = int(self._settings.gmb_reply_ai_chain_timeout_seconds) + int(
            self._settings.gmb_reply_ai_lock_ttl_margin_seconds
        )
        acquired, backend_ok = await self._acquire_lock(lock_key, lock_ttl)
        if backend_ok and not acquired:
            raise ConflictException("A reply is already being generated for this review")
        try:
            return await self._run_generation(review, location, regenerate=regenerate)
        finally:
            if backend_ok and acquired:
                try:
                    await self._redis.release_idempotency_lock(lock_key)
                except Exception:  # noqa: BLE001 - lock release is best-effort
                    pass

    async def _run_generation(
        self, review: GmbReview, location: GmbLocation, *, regenerate: bool
    ) -> dict:
        # Re-check inside the lock so two racing "generate" calls can't
        # both create a first attempt.
        if not regenerate:
            existing = await self._attempts.get_current(review.id)
            if existing is not None:
                return self._outcome(existing)

        total = await self._attempts.count_for_review(review.id)
        if total >= self._settings.gmb_reply_ai_max_attempts_per_review:
            raise RateLimitException(
                "You have reached the maximum number of generation attempts for this review"
            )

        attempt = await self._attempts.next_attempt(review.id)
        inp = await self._build_input(review, location)

        # `self._generator` is the sendlo_ai-backed router generator, the
        # template stub, or the unconfigured stub. The outer `wait_for` is
        # a hard safety net above the router's own deadline — never the
        # operative bound (mirrors review-service's exact reasoning).
        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.gmb_reply_ai_chain_timeout_seconds + 5.0,
            )
        except NotImplementedError as exc:
            logger.warning(
                "gmb_reply_generation.provider_unconfigured", extra={"review_id": str(review.id)}
            )
            raise ExternalServiceException("AI reply generation is not available") from exc
        except ProviderError as exc:
            if exc.kind is AIErrorKind.NO_PROVIDER:
                logger.warning(
                    "gmb_reply_generation.no_provider", extra={"review_id": str(review.id)}
                )
                raise ExternalServiceException("AI reply generation is not available") from exc
            return await self._fail(
                review, location, inp, attempt,
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model, cause=exc,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - explicit for clarity
            return await self._fail(
                review, location, inp, attempt,
                error_kind="TIMEOUT", provider=None, model=None, cause=exc,
            )
        except Exception as exc:  # noqa: BLE001 - any other failure -> FAILED row + 502
            kind = _classify_provider_error(exc)
            return await self._fail(
                review, location, inp, attempt,
                error_kind=kind, provider=None, model=None, cause=exc,
            )

        # Validation already ran inside `sendlo_ai.ProviderRouter.run()` via
        # the `validate` callback wired in `RouterGMBReplyGenerator` — a
        # rejected output surfaces as a `ProviderError` above, not here.
        text = (result.text or "").strip()
        now = utcnow()
        try:
            row = await self._attempts.create(
                gmb_review_id=review.id,
                gmb_location_id=location.id,
                attempt=attempt,
                status=GmbReplyGenerationStatus.SUCCEEDED,
                generated_text=text,
                generated_text_char_count=len(text),
                provider=result.provider,
                model=result.model,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                input_hash=_hash_input(inp),
                input_snapshot=_redacted_snapshot(inp),
                succeeded_at=now,
            )
            await self._attempts.set_current(review.id, row)
        except IntegrityError as exc:
            # Lost a race (lock backend unavailable) — the winner's row and
            # is_current stand; this attempt persists nothing further.
            raise ConflictException(
                "A reply is already being generated for this review"
            ) from exc

        await self._db.commit()
        logger.info(
            "gmb_reply_generation.succeeded",
            extra={"review_id": str(review.id), "attempt": attempt, "provider": result.provider},
        )
        return self._outcome(row)

    async def _fail(
        self,
        review: GmbReview,
        location: GmbLocation,
        inp: GMBReplyGenerationInput,
        attempt: int,
        *,
        error_kind: str,
        provider: str | None,
        model: str | None,
        cause: Exception,
    ) -> dict:
        """Persist a FAILED attempt row, COMMIT it (so the failure survives
        the 502), then raise. Mirrors review-service's `_fail`."""
        now = utcnow()
        await self._attempts.create(
            gmb_review_id=review.id,
            gmb_location_id=location.id,
            attempt=attempt,
            status=GmbReplyGenerationStatus.FAILED,
            error_kind=error_kind,
            provider=provider,
            model=model,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            failed_at=now,
        )
        await self._db.commit()
        logger.warning(
            "gmb_reply_generation.failed",
            extra={"review_id": str(review.id), "attempt": attempt, "error_kind": error_kind},
        )
        retryable = is_retryable_hint(AIErrorKind(error_kind)) if error_kind in AIErrorKind.__members__ else True
        raise ExternalServiceException(
            "Reply generation failed" + (" — you can try again" if retryable else "")
        ) from cause

    # ------------------------------------------------------------------
    async def _build_input(
        self, review: GmbReview, location: GmbLocation
    ) -> GMBReplyGenerationInput:
        context = await self._contexts.get_by_location_id(location.id)
        business_name = (
            (context.business_name if context else None)
            or location.display_name
            or "our business"
        )
        return GMBReplyGenerationInput(
            review_text=(review.comment or "").strip() or None,
            star_rating=review.star_rating,
            reviewer_display_name=review.reviewer_display_name,
            business_name=business_name,
            category=context.category if context else None,
            brand_tone=context.brand_tone if context else None,
            brand_instructions=context.brand_instructions if context else None,
            forbidden_topics=list(context.forbidden_topics) if context and context.forbidden_topics else [],
            preferred_phrases=list(context.preferred_phrases) if context and context.preferred_phrases else [],
            sign_off=context.sign_off if context else None,
            escalation_contact=context.escalation_contact if context else None,
            language=(context.language if context and context.language else "en"),
            max_chars=self._settings.gmb_reply_ai_output_max_chars,
        )

    def _outcome(self, row: GmbReplyGenerationAttempt) -> dict:
        status = "ready" if row.status == GmbReplyGenerationStatus.SUCCEEDED else "failed"
        return {
            "status": status,
            "reply": {
                "attempt": row.attempt,
                "reply_text": row.generated_text,
                "char_count": row.generated_text_char_count,
                "provider": row.provider,
                "model": row.model,
                "created_at": row.created_at,
            }
            if status == "ready"
            else None,
        }

    async def _acquire_lock(self, key: str, ttl: int) -> tuple[bool, bool]:
        """Returns (acquired, backend_ok). On backend error, proceed
        unguarded — the partial-unique index is the backstop."""
        try:
            got = await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001
            logger.warning("gmb_reply_generation.lock_backend_unavailable", extra={"key": key})
            return True, False


# ----------------------------------------------------------------------
# Module-level pure helpers
# ----------------------------------------------------------------------
def _classify_provider_error(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    text = f"{name} {exc}".lower()
    if "timeout" in text:
        return "TIMEOUT"
    if any(w in text for w in ("auth", "unauthorized", "forbidden", "credential", "api key", "apikey")):
        return "AUTHENTICATION_ERROR"
    if any(w in text for w in ("connection", "connect", "unavailable", "network", "dns", "refused")):
        return "PROVIDER_UNAVAILABLE"
    return "UNKNOWN"


def _hash_input(inp: GMBReplyGenerationInput) -> str:
    canonical = json.dumps(asdict(inp), sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redacted_snapshot(inp: GMBReplyGenerationInput) -> dict:
    """Structure and counts ONLY. Never the verbatim review text or
    reviewer name — those are Google-sourced Content (see
    `GmbReview`'s own module docstring) and stay only on the review row
    itself, which this attempt row cascade-deletes with."""
    return {
        "star_rating": inp.star_rating,
        "business_name": inp.business_name,
        "category": inp.category,
        "has_review_text": bool(inp.review_text),
        "review_text_char_count": len(inp.review_text) if inp.review_text else 0,
        "has_reviewer_name": bool(inp.reviewer_display_name),
        "forbidden_topics_count": len(inp.forbidden_topics),
        "preferred_phrases_count": len(inp.preferred_phrases),
        "has_sign_off": bool(inp.sign_off),
        "has_escalation_contact": bool(inp.escalation_contact),
        "language": inp.language,
        "max_chars": inp.max_chars,
    }
