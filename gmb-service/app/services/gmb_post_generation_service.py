"""AI-COMMON-4: AI-assisted Google Business Profile post content —
generation + persistence only. NO Google publishing (Google Business
Profile has no post-publishing integration anywhere in this codebase to
connect to — confirmed by inspection of `app/services/google_client.py`;
this phase does not add one).

Mirrors `GmbReplyGenerationService`'s (AI-COMMON-3) failure-isolation
pattern (a FAILED row is persisted and explicitly COMMITTED before
raising, so it survives the 502) but differs from it in two deliberate
ways:

1. **No `is_current`/regenerate concept.** A reply attaches to a
   pre-existing `GmbReview`; a post has no such anchor — the generation
   call itself creates the draft. Each call independently creates its own
   row; there is no "the current post for this location" to move a
   pointer between.
2. **No Redis mutual-exclusion lock.** The lock in AI-COMMON-3 protects
   the `is_current` partial-unique index from a concurrent-write race.
   Since post generation has no shared mutable pointer, two concurrent
   calls simply create two independent rows — correct, not a race.
   Anti-abuse protection is a Redis rate limit at the API layer instead
   (`app/api/v1/posts.py`), matching the same `build_rate_limit_dependency`
   convention already used for reply generation and OAuth.

`AutomationStatus` (`gmb_automation_settings`) is documented, by its own
model docstring, as "per-location AI **review-reply** automation
configuration" — a reply-specific kill switch. Post generation is
deliberately NOT gated by it; repurposing a reply-scoped switch for an
unrelated content type would be a scope overreach this phase avoids.
Ownership (only the location's own owner may generate) is still enforced.

--- GMB-10B-2: automatic topic selection ---
`generate()` no longer passes the raw request `topic` straight into
`_build_input` — it first resolves the FINAL topic via
`_resolve_selected_topic` (manual > least-recently-used Google service >
Google primary category > the existing safe "no topic" fallback; see
`app.services.post_topic_selection`'s own module docstring for the full
algorithm). The resolved `SelectedTopic.text` is what `_build_input`
receives as `topic` — `build_post_messages`/the AI provider/the template
provider are all completely unaware anything changed; they still just
read `inp.topic` exactly as before. `SelectedTopic.kind`/`key`/`label`
are persisted onto the resulting `GmbPostGenerationAttempt` row (on both
the success and the `_fail` path) as a reproducible identity record —
see that model's own module docstring.

--- GMB-11C: topic source + service context ---
The Google primary category is no longer a topic (see
`post_topic_selection`'s module docstring); it stays LOCATION context.
Automatic RECURRING generation (`require_topic=True`, passed only by the
series service) refuses BEFORE any AI call, persisting no row, when no topic
can be selected (no manual topic, no eligible service) — it must never
manufacture a generic "about the business" post. The series worker handles
that like any other generation failure (bounded retry, then
GENERATION_FAILED). An owner's own interactive request keeps the documented
contract that `topic` is optional (the existing safe NONE outcome). The
location's eligible services are passed to generation as `services` —
grounded business facts, separate from the topic.

--- GMB-11G: owner service catalog ---
The location's ACTIVE owner services (`gmb_owner_services`) are loaded ONCE per
call and merged with the Google services (`merged_service_candidates`). The
merged pool feeds both topic selection (same LRU, one history query covering
every key incl. aliases) and `services`, so an owner service is a grounded
fact exactly like a Google one.

--- GMB-12G-1: manual topic relevance ---
For the owner's MANUAL topic only, the model returns a structured `topic_fit`
verdict in the SAME call (no second AI call); `validate_post_output` rejects
"unrelated" as `unrelated_topic` (a terminal rejection: the router never spends
its fallback provider on it). The FAILED attempt is committed and the caller gets
`GenerationBlockedError(TOPIC_UNRELATED)`. A repeat of that exact normalised topic
at that location within `GMB_POST_UNRELATED_TOPIC_BLOCK_DAYS` is refused before
any AI call (one bounded query, no attempt row, no image). Relevance is separate
from grounding: the manual topic still feeds the validator's grounding corpus.

--- GMB-11D: recent post history ---
Each `generate()` reads this location's `_RECENT_POST_LIMIT` most recent posts
in ONE bounded query (`list_recent_content`) and passes them as
`recent_posts`, so the model can pick a different angle/opening/title/CTA.
History changes HOW the selected topic is written, never WHICH topic is
selected (service LRU above is untouched), and it is never a source of fact.
It is read per call, after the previous call committed, so consecutive series
occurrences each see the drafts generated before them. A history read error
propagates like the topic-rotation read above it — generation never silently
continues on partial context.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import asdict

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    GmbPostGenerationBlockReason,
    GmbPostGenerationStatus,
    GmbPostType,
    GmbPostWorkflowStatus,
)
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.services.ai.post_input import BusinessService, GMBPostGenerationInput, RecentPost
from app.services.ai.post_port import GMBPostGenerator
from app.services.ai.post_validation import UNRELATED_TOPIC
from app.services.gmb_post_image_service import GmbPostImageService
from app.services.location_service import _normalize_label
from app.services.post_topic_selection import (
    TOPIC_KIND_MANUAL,
    TOPIC_KIND_NONE,
    OwnerServiceItem,
    SelectedTopic,
    ServiceCandidate,
    merged_service_candidates,
    resolve_selected_topic,
)
from sendlo_ai import AIErrorKind, ProviderError, is_retryable_hint
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_generation")

# GMB-11C: bounds the service list sent to the model (a location can list many
# services); the selected service is always first, so it is never cut off.
_MAX_PROMPT_SERVICES = 25

# GMB-11D: recent-history bounds. Five posts is enough to see the angles/openings/
# CTAs a reader would recently have seen; each body is cut (at a word boundary)
# to its opening ~700 chars — hook, angle and structure survive, and the history
# adds at most ~5 x 700 chars to the prompt.
_RECENT_POST_LIMIT = 5
_RECENT_POST_BODY_CHARS = 700


class GenerationBlockedError(ValidationException):
    """GMB-11F: generation refused. Still a `ValidationException` (unchanged
    HTTP 422 semantics), but carries a stable `block_reason` so callers never
    depend on an exception class name. GMB-12G-1: the error item also carries
    `block_reason` (additive; same `code`/`message` as before).

    Raised BEFORE any AI call (no attempt row), except `TOPIC_UNRELATED` raised
    right after the model itself judged the manual topic unrelated — then the
    FAILED attempt (`rejection_reason = unrelated_topic`) is already committed."""

    def __init__(self, message: str, *, block_reason: GmbPostGenerationBlockReason) -> None:
        super().__init__(
            message,
            errors=[{"code": self.error_code, "message": message, "block_reason": block_reason.value}],
        )
        self.block_reason = block_reason


TOPIC_UNRELATED_MESSAGE = (
    "This topic doesn't appear to be related to your business, so no post was generated. "
    "Choose a topic your customers would expect from your business, or add the service in Sendlo first"
)


async def topic_recently_judged_unrelated(
    attempts: GmbPostGenerationAttemptRepository, settings: Settings, *, location_id: uuid.UUID, topic: str | None
) -> bool:
    """GMB-12G-1, shared by generation and series create/edit: True iff this exact
    (normalised) manual topic was rejected as `unrelated_topic` at this location
    within `GMB_POST_UNRELATED_TOPIC_BLOCK_DAYS`. One bounded query; no AI call."""
    days = settings.gmb_post_unrelated_topic_block_days
    identity = manual_topic_identity(topic)
    if days <= 0 or identity is None:
        return False
    labels = await attempts.list_recent_unrelated_topic_labels(gmb_location_id=location_id, within_days=days)
    return any(manual_topic_identity(label) == identity for label in labels)


def manual_topic_identity(topic: str | None) -> str | None:
    """GMB-12G-1: the identity used to recognise a repeated manual topic — the
    repository's existing label normalisation (`location_service._normalize_label`:
    control characters stripped, whitespace collapsed, trimmed) casefolded, the
    same case-insensitive EXACT matching owner services use (`owner_topic_key`).
    Never fuzzy: a reworded topic is a different identity."""
    normalized = _normalize_label(topic)
    return normalized.casefold() if normalized else None


class GmbPostGenerationService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        location_repo: GmbLocationRepository,
        context_repo: BusinessContextRepository,
        attempt_repo: GmbPostGenerationAttemptRepository,
        generator: GMBPostGenerator,
        image_service: GmbPostImageService | None = None,
        owner_service_repo: GmbOwnerServiceRepository | None = None,
    ) -> None:
        self._db = db
        # GMB-11G: optional so every existing caller keeps working; defaults to
        # the same session.
        self._owner_services = owner_service_repo or GmbOwnerServiceRepository(db)
        self._settings = settings
        self._locations = location_repo
        self._contexts = context_repo
        self._attempts = attempt_repo
        self._generator = generator
        # GMB-10D: optional — `None` (the default, and every pre-10D caller)
        # means no thumbnail is ever considered. See `GmbPostImageService`.
        self._image_service = image_service

    async def _load_owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location

    async def get(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        row = await self._attempts.get_owned_by_user(post_id=post_id, user_id=user_id)
        if row is None:
            raise NotFoundException("Generated post not found")
        return row

    async def list_for_location(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, offset: int, limit: int, view: str | None = None
    ) -> tuple[list[GmbPostGenerationAttempt], int]:
        await self._load_owned_location(user_id=user_id, location_id=location_id)
        return await self._attempts.list_for_location(
            gmb_location_id=location_id, offset=offset, limit=limit, view=view
        )

    # ------------------------------------------------------------------
    async def generate(
        self,
        *,
        user_id: uuid.UUID,
        location_id: uuid.UUID,
        post_type: GmbPostType,
        topic: str | None,
        details: str | None,
        cta_text: str | None,
        offer_details: str | None,
        event_details: str | None,
        # GMB-10G (recurring series): optional — an ordinary caller passes none.
        # Links the resulting SUCCEEDED draft to its occurrence (a partial unique
        # index allows only one per occurrence). Deliberately the ONLY series-aware
        # parameter here: the structured CTA template is OWNER-INPUT-ONLY (GMB-8)
        # and is applied by `GmbPostSeriesService` directly on the attempt AFTER
        # generation, never threaded through this shared service — see
        # `test_ai_generation_service_never_writes_structured_cta_fields`.
        series_occurrence_id: uuid.UUID | None = None,
        # GMB-11C: True only for automatic recurring generation — see the
        # module docstring. Interactive callers keep `topic` optional.
        require_topic: bool = False,
    ) -> GmbPostGenerationAttempt:
        location = await self._load_owned_location(user_id=user_id, location_id=location_id)

        # Domain contract (Step 13): never let the model invent an offer or
        # event that the owner didn't actually supply. Reject up front —
        # never silently fall back to an UPDATE post instead of what was
        # asked for.
        if post_type is GmbPostType.OFFER and not (offer_details or "").strip():
            raise ValidationException("offer_details is required when post_type is OFFER")
        if post_type is GmbPostType.EVENT and not (event_details or "").strip():
            raise ValidationException("event_details is required when post_type is EVENT")

        owner_items = await self._active_owner_services(location.id)  # GMB-11G: one query
        selected_topic = await self._resolve_selected_topic(location, manual_topic=topic, owner_items=owner_items)
        if selected_topic.kind == TOPIC_KIND_MANUAL and await self.topic_recently_judged_unrelated(
            location.id, selected_topic.label
        ):
            # GMB-12G-1: the model already judged this exact topic unrelated here —
            # refuse before any AI call (no attempt row, no image).
            reason = GmbPostGenerationBlockReason.TOPIC_UNRELATED
            logger.info("gmb_post_generation.topic_blocked", extra={"location_id": str(location.id), "reason": reason.value})
            raise GenerationBlockedError(TOPIC_UNRELATED_MESSAGE, block_reason=reason)
        if require_topic and selected_topic.kind == TOPIC_KIND_NONE:
            # GMB-11C: never let automatic generation fall back to a generic
            # business post (the category is not a topic).
            reason = GmbPostGenerationBlockReason.NO_TOPIC_AVAILABLE
            logger.info("gmb_post_generation.no_topic", extra={"location_id": str(location.id), "reason": reason.value})
            raise GenerationBlockedError(
                "No post topic is available: add services in Sendlo or sync services from your "
                "Google Business Profile so one can be chosen automatically, or set a series topic",
                block_reason=reason,
            )
        recent_posts = await self._recent_posts(location.id)
        # Loaded once and reused by `_build_input` AND (GMB-10D) the image
        # step — no second query for the same row.
        context = await self._contexts.get_by_location_id(location.id)

        candidates = merged_service_candidates(location.service_items, owner_items)
        inp = await self._build_input(
            location,
            context=context,
            post_type=post_type,
            topic=selected_topic.text,
            details=details,
            cta_text=cta_text,
            offer_details=offer_details,
            event_details=event_details,
            services=_service_facts(candidates, selected_topic),
            recent_posts=recent_posts,
            topic_is_manual=selected_topic.kind == TOPIC_KIND_MANUAL,
        )

        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.gmb_post_ai_chain_timeout_seconds + 5.0,
            )
        except NotImplementedError as exc:
            logger.warning(
                "gmb_post_generation.provider_unconfigured", extra={"location_id": str(location.id)}
            )
            raise ExternalServiceException("AI post generation is not available") from exc
        except ProviderError as exc:
            if exc.kind is AIErrorKind.NO_PROVIDER:
                logger.warning(
                    "gmb_post_generation.no_provider", extra={"location_id": str(location.id)}
                )
                raise ExternalServiceException("AI post generation is not available") from exc
            return await self._fail(
                location, inp, selected_topic,
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model, cause=exc,
                # GMB-11E: set only for an output the validator rejected.
                rejection_reason=getattr(exc, "rejection_reason", None),
                finish_reason=getattr(exc, "finish_reason", None),
                rejection_tokens=getattr(exc, "rejection_tokens", ()),
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - explicit for clarity
            return await self._fail(
                location, inp, selected_topic, error_kind="TIMEOUT", provider=None, model=None, cause=exc,
            )
        except Exception as exc:  # noqa: BLE001 - any other failure -> FAILED row + 502
            kind = _classify_provider_error(exc)
            return await self._fail(
                location, inp, selected_topic, error_kind=kind, provider=None, model=None, cause=exc,
            )

        # Validation already ran inside `sendlo_ai.ProviderRouter.run()` via
        # the `validate` callback wired in `RouterGMBPostGenerator`.
        now = utcnow()
        row = await self._attempts.create(
            gmb_location_id=location.id,
            post_type=post_type,
            status=GmbPostGenerationStatus.SUCCEEDED,
            # GMB-6: the initial owner-workflow state — see
            # `GmbPostWorkflowStatus`'s own docstring. This is the ONLY
            # GMB-6 touch to this file; edit/approve/publish live in the
            # separate `GmbPostPublishingService` (this module still never
            # imports `google_client` — see
            # `test_gmb_post_no_google_publishing.py`).
            workflow_status=GmbPostWorkflowStatus.GENERATED.value,
            title=result.title,
            body=result.body,
            body_char_count=len(result.body),
            cta_text=result.cta_text,
            provider=result.provider,
            model=result.model,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            topic_kind=selected_topic.kind,
            topic_key=selected_topic.key,
            topic_label=selected_topic.label,
            succeeded_at=now,
            series_occurrence_id=series_occurrence_id,
        )
        await self._db.commit()
        logger.info(
            "gmb_post_generation.succeeded",
            extra={"location_id": str(location.id), "post_type": post_type.value, "provider": result.provider},
        )
        # GMB-10D: the text attempt is committed and valid BEFORE any image
        # work. `schedule_for_attempt` never raises and only ever writes the
        # `image_*` columns, so a failed/skipped thumbnail cannot affect the
        # text or the response. `None`/mode-off -> no image considered.
        # GMB-12C: the image is grounded in the SAME selected service (no
        # extra query); the API's instance only queues a `remote` image.
        if self._image_service is not None:
            await self._image_service.schedule_for_attempt(
                row, location=location, context=context, service=_selected_service(candidates, selected_topic),
            )
        return row

    async def _fail(
        self,
        location: GmbLocation,
        inp: GMBPostGenerationInput,
        selected_topic: SelectedTopic,
        *,
        error_kind: str,
        provider: str | None,
        model: str | None,
        cause: Exception,
        rejection_reason: str | None = None,
        finish_reason: str | None = None,
        rejection_tokens: tuple[str, ...] = (),
    ) -> GmbPostGenerationAttempt:
        """Persist a FAILED attempt row, COMMIT it (so the failure survives
        the 502), then raise. Mirrors `GmbReplyGenerationService._fail`.

        Still records `selected_topic`'s identity (GMB-10B-2) — the
        attempt genuinely WAS for that topic even though generation
        itself failed; `get_last_used_at_for_topic_keys` only counts
        `SUCCEEDED` rows, so a FAILED attempt never makes a service look
        falsely "recently used."
        """
        now = utcnow()
        await self._attempts.create(
            gmb_location_id=location.id,
            post_type=GmbPostType(inp.post_type),
            status=GmbPostGenerationStatus.FAILED,
            error_kind=error_kind,
            rejection_reason=(rejection_reason or None) and rejection_reason[:64],
            finish_reason=(finish_reason or None) and finish_reason[:32],
            provider=provider,
            model=model,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            topic_kind=selected_topic.kind,
            topic_key=selected_topic.key,
            topic_label=selected_topic.label,
            failed_at=now,
        )
        await self._db.commit()
        extra = {"location_id": str(location.id), "error_kind": error_kind,
                 "rejection_reason": rejection_reason, "finish_reason": finish_reason}
        if rejection_tokens:
            # GMB-13A (F-2): already sanitised and bounded by the validator; log only,
            # never persisted (no column) and never in the API response.
            extra["rejection_tokens"] = list(rejection_tokens)
        logger.warning("gmb_post_generation.failed", extra=extra)
        if rejection_reason == UNRELATED_TOPIC:
            # GMB-12G-1: the model judged the owner's manual topic unrelated to the
            # business. The FAILED row above is the record (and the key of the
            # pre-AI block for a repeat); the caller gets the structured block.
            raise GenerationBlockedError(
                TOPIC_UNRELATED_MESSAGE, block_reason=GmbPostGenerationBlockReason.TOPIC_UNRELATED
            ) from cause
        retryable = is_retryable_hint(AIErrorKind(error_kind)) if error_kind in AIErrorKind.__members__ else True
        raise ExternalServiceException(
            "Post generation failed" + (" — you can try again" if retryable else "")
        ) from cause

    # ------------------------------------------------------------------
    async def topic_recently_judged_unrelated(self, location_id: uuid.UUID, topic: str | None) -> bool:
        """GMB-12G-1: True iff this exact (normalised) manual topic was rejected as
        `unrelated_topic` at this location within the block window. One bounded
        query; no AI call."""
        return await topic_recently_judged_unrelated(
            self._attempts, self._settings, location_id=location_id, topic=topic
        )

    async def _active_owner_services(self, location_id: uuid.UUID) -> list[OwnerServiceItem]:
        rows = await self._owner_services.list_active_for_location(location_id)
        return [OwnerServiceItem(name=r.name, description=r.description) for r in rows]

    async def _resolve_selected_topic(
        self, location: GmbLocation, *, manual_topic: str | None, owner_items: list[OwnerServiceItem] | None = None
    ) -> SelectedTopic:
        """GMB-10B-2: the one call site for automatic topic selection —
        see `app.services.post_topic_selection`'s module docstring for
        the full priority chain and algorithm. This method's only job is
        the one bounded, location-scoped DB lookup that algorithm needs
        for least-recently-used rotation; the selection logic itself is
        entirely pure functions, independently unit-tested.

        No Google API call happens here, ever — `location.service_items` is
        an already-persisted snapshot (GMB-10B-1's profile-sync pipeline).
        The primary category is not a topic source (GMB-11C).

        When an explicit, non-whitespace-only manual topic is supplied,
        this skips the service/history lookup entirely — §3 of the
        GMB-10B-2 brief requires automatic selection not run at all in
        that case, and this also avoids an unnecessary DB round-trip on
        the overwhelmingly common "owner typed a topic" path.
        """
        stripped_manual = (manual_topic or "").strip()
        if stripped_manual:
            return SelectedTopic(
                text=stripped_manual, kind=TOPIC_KIND_MANUAL, key=None, label=stripped_manual
            )

        candidates = merged_service_candidates(location.service_items, owner_items)
        last_used_at: dict = {}
        if candidates:
            # ONE query for the whole merged pool, aliases included (GMB-11G).
            last_used_at = await self._attempts.get_last_used_at_for_topic_keys(
                gmb_location_id=location.id, topic_keys=[k for c in candidates for k in c.all_keys]
            )
        return resolve_selected_topic(
            manual_topic=manual_topic,
            service_items=location.service_items,
            last_used_at=last_used_at,
            owner_services=owner_items,
        )

    # ------------------------------------------------------------------
    async def _recent_posts(self, location_id: uuid.UUID) -> list[RecentPost]:
        """GMB-11D: one bounded, location-scoped query — see the module docstring."""
        rows = await self._attempts.list_recent_content(
            gmb_location_id=location_id, limit=_RECENT_POST_LIMIT, body_chars=_RECENT_POST_BODY_CHARS + 1
        )
        return [
            RecentPost(
                post_type=getattr(post_type, "value", post_type), title=title,
                body=_truncate_at_word(body or "", _RECENT_POST_BODY_CHARS), cta_text=cta_text,
                topic_kind=topic_kind, topic_label=topic_label,
            )
            for post_type, title, body, cta_text, topic_kind, topic_label in rows
            if (body or "").strip()
        ]

    # ------------------------------------------------------------------
    async def _build_input(
        self,
        location: GmbLocation,
        *,
        context,
        post_type: GmbPostType,
        topic: str | None,
        details: str | None,
        cta_text: str | None,
        offer_details: str | None,
        event_details: str | None,
        services: list[BusinessService] | None = None,
        recent_posts: list[RecentPost] | None = None,
        topic_is_manual: bool = False,
    ) -> GMBPostGenerationInput:
        business_name = (
            (context.business_name if context else None) or location.display_name or "our business"
        )
        return GMBPostGenerationInput(
            post_type=post_type,
            business_name=business_name,
            category=context.category if context else None,
            description=context.description if context else None,
            brand_tone=context.brand_tone if context else None,
            brand_instructions=context.brand_instructions if context else None,
            forbidden_topics=list(context.forbidden_topics) if context and context.forbidden_topics else [],
            preferred_phrases=list(context.preferred_phrases) if context and context.preferred_phrases else [],
            sign_off=context.sign_off if context else None,
            language=(context.language if context and context.language else "en"),
            topic=topic,
            details=details,
            cta_text=cta_text,
            offer_details=offer_details,
            event_details=event_details,
            # GMB-10C: Google-owned location facts, straight from the
            # already-loaded `GmbLocation` row — no extra query/Google call.
            google_category=location.primary_category_name,
            address=location.address,
            website_uri=location.website_uri,
            services=list(services or []),
            recent_posts=list(recent_posts or []),
            max_chars=self._settings.gmb_post_ai_output_max_chars,
            topic_is_manual=topic_is_manual,
        )


# ----------------------------------------------------------------------
# Module-level pure helpers
# ----------------------------------------------------------------------
def _service_facts(candidates: list[ServiceCandidate], selected: SelectedTopic) -> list[BusinessService]:
    """GMB-11C/11G: the merged Google + owner pool (the same eligibility rules
    topic selection uses — an unresolved structured item is never a fact),
    selected service first, bounded by `_MAX_PROMPT_SERVICES` IN TOTAL."""
    candidates = list(candidates)
    candidates.sort(key=lambda c: c.key != selected.key)  # stable: selected first, else persisted order
    return [BusinessService(name=c.label, description=c.description) for c in candidates[:_MAX_PROMPT_SERVICES]]


def _selected_service(candidates: list[ServiceCandidate], selected: SelectedTopic) -> BusinessService | None:
    """GMB-12C: the ONE selected service (image grounding), or None for a
    manual / no topic."""
    for c in candidates:
        if selected.key is not None and c.key == selected.key:
            return BusinessService(name=c.label, description=c.description)
    return None


def _truncate_at_word(text: str, limit: int) -> str:
    """Deterministic: unchanged when within `limit`; otherwise cut at the last
    whitespace before it and marked with an ellipsis."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).rstrip() + "…"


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


def _hash_input(inp: GMBPostGenerationInput) -> str:
    canonical = json.dumps(asdict(inp), sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redacted_snapshot(inp: GMBPostGenerationInput) -> dict:
    """Structure and counts ONLY. Never the verbatim owner-supplied
    topic/details/offer/event text — mirrors
    `GmbReplyGenerationAttempt`'s redaction discipline."""
    return {
        "post_type": GmbPostType(inp.post_type).value,
        "business_name": inp.business_name,
        "category": inp.category,
        # GMB-10C: Google-owned location facts, not owner-supplied
        # per-post text — presence flags only, same discipline as topic.
        "has_google_category": bool(inp.google_category),
        "has_address": bool(inp.address),
        "has_website_uri": bool(inp.website_uri),
        "has_description": bool(inp.description),
        "has_topic": bool(inp.topic),
        "has_details": bool(inp.details),
        "has_cta_text": bool(inp.cta_text),
        "has_offer_details": bool(inp.offer_details),
        "has_event_details": bool(inp.event_details),
        # GMB-11C: count only, same discipline as forbidden_topics/preferred_phrases.
        "services_count": len(inp.services),
        # GMB-11D: count only — history text is already stored on its own rows.
        "recent_posts_count": len(inp.recent_posts),
        "forbidden_topics_count": len(inp.forbidden_topics),
        "preferred_phrases_count": len(inp.preferred_phrases),
        "language": inp.language,
        "max_chars": inp.max_chars,
    }
