"""RC-4: AI-generated customer review — GOOGLE / 4-5 star route only.

Runs in the public customer runtime (explicitly allowed for RC-4, unlike
the RC-2-AI questionnaire generator). The customer explicitly triggers it
after `REVIEW_COLLECTED`; `POST /words` never calls it.

Hard rules enforced here:

  - GOOGLE route + `REVIEW_COLLECTED` state + an existing `review_collection`
    are required; anything else is a 409 (or 404/410 for the token/session).
  - The request body is only `{session_token}` (+ `{text}` for an edit).
    Rating, route, services, pinned questionnaire versions, questions,
    answers, niche, business context and location are all derived from the
    session and the pinned RC-2/RC-3 records — never trusted from the client.
  - An AI failure never touches `review_sessions`, `review_collections` or
    the `is_current` pointer. It records at most one `FAILED`
    `generated_reviews` row and returns a 502.
  - Every generation attempt is an immutable row. Regeneration is a NEW
    row; `is_current` moves to the latest success. Prior rows — including
    their `edited_text` — are never overwritten.
  - Customer / AI / edited text is never logged and never placed in an
    event (lengths only).

Concurrency: the whole critical section — cap check → attempt allocation →
provider call → validation → persist → set_current → enqueue → commit —
runs under the Redis lock `review-gen:{session_id}`. The
`uq_review_generated_reviews_current` partial-unique index is the DB
backstop if the lock backend is unavailable (a concurrent loser gets a
409, never a 500).

The min-input-overlap check in `_validate_output` is a PLAUSIBILITY /
anti-garbage backstop — format, length, and lexical overlap with the
supplied input. It is NOT factuality verification and does not detect
fabricated claims; grounding is the provider prompt's responsibility.
"""

import asyncio
import hashlib
import json
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import GeneratedReviewStatus, QuestionKind, ReviewRoute, SessionState
from app.models.generated_review import GeneratedReview
from app.models.review_session import ReviewSession
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.ai.input import GroundedAnswer, ReviewGenerationInput
from app.services.ai.port import ReviewGenerator
from app.services.ai.review_validation import REVIEW_REJECTION_REASONS, validate_review_output
from app.services.campaign_resolver import CampaignContext, load_flow_session
from sendlo_ai import AIErrorKind, ProviderError, is_retryable_hint
from sendlo_shared.event_bus import (
    ReviewEditedEvent,
    ReviewGeneratedEvent,
    ReviewGenerationFailedEvent,
)
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    RateLimitException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.review_generation")

_CONTEXT_KEYS = (
    "brand_tone",
    "preferred_terminology",
    "emphasize",
    "avoid",
    "review_writing_preferences",
    "additional_instructions",
    "business_description",
)


@dataclass
class GenerationOutcome:
    status: str  # "ready" | "none" | "failed"
    row: GeneratedReview | None
    successes: int
    total_attempts: int
    already_generated: bool
    max_generations: int

    @property
    def attempt(self) -> int | None:
        return self.row.attempt if self.row is not None else None

    @property
    def can_regenerate(self) -> bool:
        return self.successes < self.max_generations

    @property
    def regenerations_remaining(self) -> int:
        return max(0, self.max_generations - self.successes)


class ReviewGenerationService:
    def __init__(
        self,
        *,
        settings: Settings,
        session: AsyncSession,
        redis: RedisClient,
        campaign_repo: CampaignRepository,
        location_repo: LocationRepository,
        business_repo: BusinessRepository,
        session_repo: ReviewSessionRepository,
        outbox_repo: ReviewOutboxRepository,
        session_q_repo: SessionQuestionnaireRepository,
        catalog_repo: CatalogRepository,
        context_repo: BusinessContextRepository,
        review_collection_repo: ReviewCollectionRepository,
        generated_review_repo: GeneratedReviewRepository,
        generator: ReviewGenerator,
    ) -> None:
        self._settings = settings
        self._db = session
        self._redis = redis
        self._campaigns = campaign_repo
        self._locations = location_repo
        self._businesses = business_repo
        self._sessions = session_repo
        self._outbox = outbox_repo
        self._sq = session_q_repo
        self._catalog = catalog_repo
        self._contexts = context_repo
        self._rc = review_collection_repo
        self._gr = generated_review_repo
        self._generator = generator

    # ------------------------------------------------------------------
    # Load + guard
    # ------------------------------------------------------------------
    async def _load(
        self, public_token: str, session_token: str
    ) -> tuple[CampaignContext, ReviewSession]:
        ctx, session = await load_flow_session(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            session_repo=self._sessions,
            public_token=public_token,
            session_token=session_token,
        )
        if session.route is not ReviewRoute.GOOGLE:
            raise ConflictException("This review session did not qualify for a public review")
        if session.state is not SessionState.REVIEW_COLLECTED:
            raise ConflictException("Finish your review before generating a polished version")
        return ctx, session

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def get_current(self, public_token: str, *, session_token: str) -> GenerationOutcome:
        _, session = await self._load(public_token, session_token)
        current = await self._gr.get_current(session.id)
        successes = await self._gr.count_for_session(
            session.id, status=GeneratedReviewStatus.SUCCEEDED
        )
        total = await self._gr.count_for_session(session.id)
        if current is not None:
            return self._outcome("ready", current, successes, total, already_generated=True)
        latest = await self._gr.get_latest(session.id)
        status = "failed" if (latest is not None and latest.status is GeneratedReviewStatus.FAILED) else "none"
        return self._outcome(status, None, successes, total, already_generated=False)

    # ------------------------------------------------------------------
    # Generate / regenerate
    # ------------------------------------------------------------------
    async def generate(
        self, public_token: str, *, session_token: str, regenerate: bool
    ) -> GenerationOutcome:
        ctx, session = await self._load(public_token, session_token)
        collection = await self._rc.get_by_session_id(session.id)
        if collection is None:
            raise ConflictException("No collected review found for this session")

        # Cheap gates — outside the lock.
        if not regenerate:
            existing = await self._gr.get_current(session.id)
            if existing is not None:
                successes = await self._gr.count_for_session(
                    session.id, status=GeneratedReviewStatus.SUCCEEDED
                )
                total = await self._gr.count_for_session(session.id)
                return self._outcome("ready", existing, successes, total, already_generated=True)
        await self._enforce_session_rate_window(session.session_token)

        # --- serialized critical section ---
        # The lock must outlive the WHOLE protected operation: the provider
        # fallback chain (AI-1), the outer `wait_for` slack, AND the DB
        # build/commit around it. PH-1-C: TTL = chain deadline + an explicit
        # safety margin (default 45 + 40 = 85s), not `chain + 10`. The DB
        # uniqueness constraints (`uq(session_id, attempt)` + partial-unique
        # `is_current`) stay the correctness backstop — this margin only
        # stops a second request from wastefully re-entering the chain while
        # the first is still finishing.
        lock_key = f"review-gen:{session.id}"
        lock_ttl = int(self._settings.review_ai_chain_timeout_seconds) + int(
            self._settings.review_ai_lock_ttl_margin_seconds
        )
        acquired, backend_ok = await self._acquire_lock(lock_key, lock_ttl)
        if backend_ok and not acquired:
            raise ConflictException("A review is already being generated for this session")
        try:
            return await self._run_generation(ctx, session, collection, regenerate=regenerate)
        finally:
            if backend_ok and acquired:
                try:
                    await self._redis.release_idempotency_lock(lock_key)
                except Exception:  # noqa: BLE001 - lock release is best-effort
                    pass

    async def _run_generation(
        self,
        ctx: CampaignContext,
        session: ReviewSession,
        collection,
        *,
        regenerate: bool,
    ) -> GenerationOutcome:
        # Re-check inside the lock so two racing "generate" calls can't both
        # create a first attempt.
        if not regenerate:
            existing = await self._gr.get_current(session.id)
            if existing is not None:
                successes = await self._gr.count_for_session(
                    session.id, status=GeneratedReviewStatus.SUCCEEDED
                )
                total = await self._gr.count_for_session(session.id)
                return self._outcome("ready", existing, successes, total, already_generated=True)

        successes = await self._gr.count_for_session(
            session.id, status=GeneratedReviewStatus.SUCCEEDED
        )
        total = await self._gr.count_for_session(session.id)
        if successes >= self._settings.review_ai_max_generations_per_session:
            raise RateLimitException(
                "You have reached the maximum number of AI reviews for this session"
            )
        if total >= self._settings.review_ai_max_attempts_per_session:
            raise RateLimitException(
                "You have reached the maximum number of generation attempts for this session"
            )

        attempt = await self._gr.next_attempt(session.id)
        inp, version_ids, service_ids = await self._build_input(ctx, session, collection)

        # --- provider call: nothing persisted yet ---
        # `self._generator` is the AI-1 `ProviderRouter`-backed generator
        # (real providers, transport + one-validation fallback, whole-chain
        # deadline), OR the template stub, OR the unconfigured stub. The
        # outer `wait_for` is a hard safety net above the router's own
        # deadline — never the operative bound.
        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.review_ai_chain_timeout_seconds + 5.0,
            )
        except NotImplementedError as exc:
            # Provider unconfigured / pending — nothing was attempted, so
            # persist NO row. Clean 502.
            logger.warning(
                "review_generation.provider_unconfigured",
                extra={"session_id": str(session.id)},
            )
            raise ExternalServiceException("AI review generation is not available") from exc
        except ProviderError as exc:
            # Normalised failure from the router: chain exhausted, a
            # terminal kind (safety refusal / invalid request), or the one
            # allowed output-validation fallback also failed.
            if exc.kind is AIErrorKind.NO_PROVIDER:
                logger.warning(
                    "review_generation.no_provider", extra={"session_id": str(session.id)}
                )
                raise ExternalServiceException("AI review generation is not available") from exc
            return await self._fail(
                ctx, session, collection, inp, attempt, version_ids, service_ids,
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model,
                public_message="Review generation failed",
                retryable=is_retryable_hint(exc.kind), cause=exc,
                rejection_reason=_safe_rejection_reason(exc),
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - explicit for clarity
            return await self._fail(
                ctx, session, collection, inp, attempt, version_ids, service_ids,
                error_kind="TIMEOUT", provider=None, model=None,
                public_message="Review generation timed out", retryable=True, cause=exc,
            )
        except Exception as exc:  # noqa: BLE001 - any other failure -> FAILED row + 502
            kind = _classify_provider_error(exc)
            retryable = kind not in ("PROVIDER_AUTH",)
            return await self._fail(
                ctx, session, collection, inp, attempt, version_ids, service_ids,
                error_kind=kind, provider=None, model=None,
                public_message="Review generation failed", retryable=retryable, cause=exc,
            )

        shape_error = _result_shape_error(result)
        if shape_error is not None:
            return await self._fail(
                ctx, session, collection, inp, attempt, version_ids, service_ids,
                error_kind="MALFORMED_OUTPUT",
                provider=getattr(result, "provider", None), model=getattr(result, "model", None),
                public_message="Review generation returned an unusable response",
                retryable=False, cause=None,
                rejection_reason=_allowlisted(shape_error),
            )

        text = (result.text or "").strip()
        ok, reason = self._validate_output(text, inp)
        if not ok:
            return await self._fail(
                ctx, session, collection, inp, attempt, version_ids, service_ids,
                error_kind="OUTPUT_VALIDATION", provider=result.provider, model=result.model,
                public_message="Review generation returned an unusable response",
                retryable=True, cause=None,
                rejection_reason=_allowlisted(reason),
            )

        # --- success ---
        now = utcnow()
        try:
            row = await self._gr.create(
                session_id=session.id,
                review_collection_id=collection.id,
                campaign_id=ctx.campaign.id,
                location_id=ctx.location.id,
                business_id=ctx.business.id,
                rating=int(session.rating),
                attempt=attempt,
                status=GeneratedReviewStatus.SUCCEEDED,
                generated_text=text,
                generated_text_char_count=len(text),
                provider=result.provider,
                model=result.model,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                input_hash=_hash_input(inp),
                input_snapshot=_redacted_snapshot(inp),
                question_set_version_ids=version_ids,
                service_ids=service_ids,
                succeeded_at=now,
            )
            await self._gr.set_current(session.id, row)
        except IntegrityError as exc:
            # Lost a race (lock backend unavailable) — the winner's row and
            # is_current stand; this attempt persists nothing.
            raise ConflictException(
                "A review is already being generated for this session"
            ) from exc

        await self._outbox.enqueue(
            ReviewGeneratedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                rating=int(session.rating),
                generated_review_id=str(row.id),
                attempt=attempt,
                provider=result.provider,
                model=result.model,
                generated_text_length=len(text),
            )
        )
        logger.info(
            "review_generation.succeeded",
            extra={
                "session_id": str(session.id),
                "attempt": attempt,
                "provider": result.provider,
                "model": result.model,
                "generated_text_length": len(text),
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
            },
        )
        return self._outcome("ready", row, successes + 1, total + 1, already_generated=False)

    async def _fail(
        self, ctx, session, collection, inp, attempt, version_ids, service_ids,
        *, error_kind, provider, model, public_message, retryable, cause,
        rejection_reason: str | None = None,
    ) -> GenerationOutcome:
        """Persist a FAILED attempt row + a content-free failed event,
        COMMIT them (so the failure survives the 502), then raise. The
        request session's later rollback is then a no-op; the session and
        the RC-3 record are untouched."""
        now = utcnow()
        await self._gr.create(
            session_id=session.id,
            review_collection_id=collection.id,
            campaign_id=ctx.campaign.id,
            location_id=ctx.location.id,
            business_id=ctx.business.id,
            rating=int(session.rating),
            attempt=attempt,
            status=GeneratedReviewStatus.FAILED,
            error_kind=error_kind,
            provider=provider,
            model=model,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            question_set_version_ids=version_ids,
            service_ids=service_ids,
            failed_at=now,
        )
        await self._outbox.enqueue(
            ReviewGenerationFailedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                attempt=attempt,
                error_kind=error_kind,
            )
        )
        await self._db.commit()
        extra = {"session_id": str(session.id), "attempt": attempt, "error_kind": error_kind}
        if rejection_reason is not None:
            # RC-FIX-2: a fixed token from `_SAFE_REJECTION_REASONS` (or
            # "unavailable") — never the review text or an exception message.
            extra["rejection_reason"] = rejection_reason
        logger.warning("review_generation.failed", extra=extra)
        # `retryable` is a coarse UI hint only — never the internal
        # `error_kind`. Carried in the envelope's `errors` list.
        raise ExternalServiceException(
            public_message, errors=[{"retryable": retryable}]
        ) from cause

    # ------------------------------------------------------------------
    # Edit
    # ------------------------------------------------------------------
    async def save_edit(
        self, public_token: str, *, session_token: str, text: str
    ) -> GenerationOutcome:
        ctx, session = await self._load(public_token, session_token)
        current = await self._gr.get_current(session.id)
        if current is None:
            raise ConflictException("Generate a review before editing it")

        clean = (text or "").strip()
        if not clean:
            raise ValidationException("The review text must not be empty")
        if len(clean) > self._settings.review_edit_max_length:
            raise ValidationException(
                f"The review exceeds the {self._settings.review_edit_max_length}-character limit"
            )

        first_edit = current.edited_text is None
        await self._gr.attach_edit(current, text=clean, at=utcnow())
        if first_edit:
            await self._outbox.enqueue(
                ReviewEditedEvent(
                    business_id=str(ctx.business.id),
                    location_id=str(ctx.location.id),
                    campaign_id=str(ctx.campaign.id),
                    session_id=str(session.id),
                    generated_review_id=str(current.id),
                    edited_text_length=len(clean),
                )
            )
        logger.info(
            "review_generation.edited",
            extra={
                "session_id": str(session.id),
                "generated_review_id": str(current.id),
                "edited_text_length": len(clean),
                "first_edit": first_edit,
            },
        )
        successes = await self._gr.count_for_session(
            session.id, status=GeneratedReviewStatus.SUCCEEDED
        )
        total = await self._gr.count_for_session(session.id)
        return self._outcome("ready", current, successes, total, already_generated=True)

    # ------------------------------------------------------------------
    # Input construction (100% server-derived)
    # ------------------------------------------------------------------
    async def _build_input(
        self, ctx: CampaignContext, session: ReviewSession, collection
    ) -> tuple[ReviewGenerationInput, list[uuid.UUID], list[uuid.UUID]]:
        selected = await self._sq.list_selected_services(session.id)
        version_ids = [s.question_set_version_id for s in selected]
        service_ids = [s.service_id for s in selected]

        service_names: list[str] = []
        for s in selected:
            svc = await self._catalog.get_service_by_id(s.service_id)
            if svc is not None:
                service_names.append(svc.name)

        questions = {
            q.id: q for q in await self._catalog.list_questions_for_versions(version_ids)
        }
        answers = await self._sq.list_answers(session.id)
        field_cap = self._settings.review_ai_field_max_chars
        qa: list[GroundedAnswer] = []
        for a in answers:
            q = questions.get(a.question_id)
            if q is None:
                continue
            rendered = _render_answer(q, a)
            if not rendered:
                continue
            qa.append(
                GroundedAnswer(
                    question_prompt=q.prompt[:field_cap],
                    answer_text=rendered[:field_cap],
                    kind=q.kind.value,
                )
            )

        context = await self._contexts.get_effective_context(ctx.business.id)

        niche_name: str | None = None
        if ctx.business.niche_id is not None:
            niche = await self._catalog.get_niche_by_id(ctx.business.niche_id)
            niche_name = niche.name if niche is not None else None
        niche_name = niche_name or ctx.business.niche

        areas = list(context.get("areas_served") or [])
        if ctx.location.area_served:
            areas.append(ctx.location.area_served)

        def _cap(value):
            return value[:field_cap] if isinstance(value, str) else value

        inp = ReviewGenerationInput(
            rating=int(session.rating),
            business_name=ctx.business.name,
            niche=niche_name,
            location_name=ctx.location.name,
            areas_served=areas,
            services=service_names,
            qa=qa,
            customer_words=(
                collection.customer_words[: self._settings.review_ai_context_max_chars]
                if collection.customer_words
                else None
            ),
            brand_tone=context.get("brand_tone"),
            preferred_terminology=dict(context.get("preferred_terminology") or {}),
            emphasize=list(context.get("emphasize") or []),
            avoid=list(context.get("avoid") or []),
            review_writing_preferences=_cap(context.get("review_writing_preferences")),
            additional_instructions=_cap(context.get("additional_instructions")),
            business_description=_cap(ctx.business.description),
            max_chars=self._settings.review_ai_output_max_chars,
            staff_name=None,
        )
        return inp, version_ids, service_ids

    # ------------------------------------------------------------------
    # Output validation — PLAUSIBILITY / anti-garbage ONLY.
    #
    # The single implementation lives in `app.services.ai.review_validation`
    # so `ProviderRouter` can invoke the exact same check to drive the
    # locked one-fallback-on-validation rule. This stays as the final gate
    # for the template path and a (redundant, guaranteed-pass) re-check for
    # the router path.
    # ------------------------------------------------------------------
    def _validate_output(self, text: str, inp: ReviewGenerationInput) -> tuple[bool, str | None]:
        return validate_review_output(
            text, inp, min_overlap_ratio=self._settings.review_ai_min_input_overlap_ratio
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _outcome(
        self,
        status: str,
        row: GeneratedReview | None,
        successes: int,
        total: int,
        *,
        already_generated: bool,
    ) -> GenerationOutcome:
        return GenerationOutcome(
            status=status,
            row=row,
            successes=successes,
            total_attempts=total,
            already_generated=already_generated,
            max_generations=self._settings.review_ai_max_generations_per_session,
        )

    async def _enforce_session_rate_window(self, session_token: str) -> None:
        try:
            limited = await self._redis.is_rate_limited(
                f"review-gen-session:{session_token}",
                limit=self._settings.review_generation_session_rate_limit,
                window_seconds=self._settings.review_generation_session_rate_window_seconds,
            )
        except Exception:  # noqa: BLE001 - a rate-limit backend blip must not block generation
            return
        if limited:
            raise RateLimitException("Too many review generations. Try again shortly.")

    async def _acquire_lock(self, key: str, ttl: int) -> tuple[bool, bool]:
        """Returns (acquired, backend_ok). On backend error, proceed
        unguarded — the partial-unique index is the backstop."""
        try:
            got = await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001
            logger.warning("review_generation.lock_backend_unavailable", extra={"key": key})
            return True, False


# ----------------------------------------------------------------------
# Module-level pure helpers
# ----------------------------------------------------------------------
def _render_answer(question, answer) -> str:
    if question.kind is QuestionKind.TEXT:
        return (answer.text_value or "").strip()
    ids = set(answer.selected_option_ids or [])
    labels = [
        o.label
        for o in sorted(question.options, key=lambda o: o.position)
        if o.id in ids
    ]
    return ", ".join(labels)


def _classify_provider_error(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    text = f"{name} {exc}".lower()
    if "timeout" in text:
        return "TIMEOUT"
    if any(w in text for w in ("auth", "unauthorized", "forbidden", "credential", "api key", "apikey")):
        return "PROVIDER_AUTH"
    if any(w in text for w in ("connection", "connect", "unavailable", "network", "dns", "refused")):
        return "PROVIDER_UNAVAILABLE"
    return "PROVIDER_ERROR"


# RC-FIX-2: the only values `rejection_reason` may take in the failure log —
# the validator's own reasons, the router generator's fallback token, and
# `_result_shape_error`'s fixed tokens. Anything else becomes "unavailable".
_SAFE_REJECTION_REASONS = REVIEW_REJECTION_REASONS | {
    "review_validation_failed", "null", "no_text", "no_provider", "no_model",
}
_OUTPUT_REJECTION_KINDS = (AIErrorKind.VALIDATION_ERROR, AIErrorKind.MALFORMED_OUTPUT)


def _allowlisted(reason: str | None) -> str:
    return reason if reason in _SAFE_REJECTION_REASONS else "unavailable"


def _safe_rejection_reason(exc: ProviderError) -> str | None:
    """The validator's reason for an output rejection. The router carries it
    as `ProviderError.detail`; for every other kind `detail` is an adapter
    string, so it is never read (None — not an output rejection)."""
    if exc.kind not in _OUTPUT_REJECTION_KINDS:
        return None
    return _allowlisted(exc.detail)


def _result_shape_error(result) -> str | None:
    if result is None:
        return "null"
    text = getattr(result, "text", None)
    if not isinstance(text, str) or not text.strip():
        return "no_text"
    if not isinstance(getattr(result, "provider", None), str):
        return "no_provider"
    if not isinstance(getattr(result, "model", None), str):
        return "no_model"
    return None


def _hash_input(inp: ReviewGenerationInput) -> str:
    canonical = json.dumps(asdict(inp), sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redacted_snapshot(inp: ReviewGenerationInput) -> dict:
    """Structure, counts, hashes and version ids ONLY. Never the verbatim
    customer words or answer text — those stay immutably in
    `review_collections` / `session_answers`."""
    return {
        "rating": inp.rating,
        "business_name": inp.business_name,
        "niche": inp.niche,
        "location_name": inp.location_name,
        "areas_served": list(inp.areas_served),
        "services": list(inp.services),  # catalog display names, not customer text
        "qa": [
            {
                "question_prompt": a.question_prompt,  # catalog content, not customer text
                "kind": a.kind,
                "answer_char_count": len(a.answer_text),
            }
            for a in inp.qa
        ],
        "customer_words_char_count": len(inp.customer_words or ""),
        "context_keys_present": sorted(k for k in _CONTEXT_KEYS if getattr(inp, k)),
        "max_chars": inp.max_chars,
    }
