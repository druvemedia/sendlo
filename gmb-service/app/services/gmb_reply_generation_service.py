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

--- GMB-4: owner edit/approve — still NO Google publishing ---
`edit()`/`approve()` add the business-owner workflow on top of the
AI-COMMON-3 generation flow above: inspect the AI draft, edit it, approve
it. They mutate the CURRENT attempt row in place (never create a new one —
only `generate(regenerate=True)` does that) and share its exact
`gmb-reply-gen:{review_id}` lock, so an edit/approve can never race a
regeneration into an inconsistent state (see `_locked_current_draft`).
Neither method calls the AI generator, Google, or extends any Content-
retention window. See `GmbReplyWorkflowStatus` for the state machine and
`GmbReview`'s own module docstring for why an expired review's Content
needs no separate check here (an expired row is already gone, so ownership
lookups on it already 404) — publishing an approved reply to Google is
GMB-5's job, not this file's.

--- GMB-5: publishing (`update_review_reply` — this codebase's ONLY
Google WRITE call for review replies, see `test_gmb_reply_publishing_
boundary.py`) ---
`publish()` consumes ONLY `approved_text` — never `edited_text`, never
re-runs AI, never accepts caller-supplied text (the API route's request
body is empty; see `app/api/v1/reply.py`). It shares the exact same
`gmb-reply-gen:{review_id}` lock as generate/edit/approve (see
`_locked_publishable_draft`), so it can never race a concurrent edit,
approve, or regenerate into an inconsistent state.

Reconciliation-before-write (the core design, per Google's OWN documented
behavior that `updateReply` "creates a reply if one does not exist" —
i.e. Google performs a blind overwrite with NO conflict detection of its
own): before ever calling `update_review_reply`, `publish()` first calls
the read-only `get_review` to see Google's CURRENT reply state.
  - Google's reply already equals `approved_text` exactly -> idempotent
    success (`PUBLISHED`), no write issued at all.
  - Google has a DIFFERENT, non-empty reply -> `CONFLICT` — never
    overwritten; requires the owner's own `edit()` + re-`approve()` (the
    same explicit-transition mechanism GMB-4 already established for
    leaving `APPROVED`) before publishing can be retried.
  - Google has no reply -> proceed to the actual write.

Unknown-outcome handling: a network/timeout/5xx/malformed-response failure
of the WRITE call itself means Google's own outcome is genuinely unknown
(the request may have been applied before the failure). Rather than
blindly retrying the write, `_reconcile_unknown_outcome` performs ONE
follow-up read and classifies from what it observes: exact match ->
`PUBLISHED`; no reply -> `PUBLISH_FAILED` (safe to retry — the write never
landed); a different reply -> `CONFLICT`. A classified 401(-after-retry)/
403/404/429 from the write itself is NOT ambiguous (Google explicitly
rejected the request) and is recorded as a plain `PUBLISH_FAILED` without
a follow-up read.

--- GMB-9C: owner-replace publishing ---
Editing and re-approving an already-`PUBLISHED` attempt (the same attempt
row — only `generate(regenerate=True)` ever creates a new one) used to be
a dead end: `publish()` could only recognize Google's current reply as
either exactly the NEW `approved_text` (idempotent success) or anything
else (unconditional `CONFLICT`) — so a re-approval could never actually
replace what Sendlo itself had just published, since by definition the
new text differs from the old.

`GmbReplyGenerationAttempt.published_text` fixes this: it is the exact
text last CONFIRMED as THIS attempt's own successful publication (see
that column's own docstring), frozen until the next confirmed publish —
untouched by `edit()`/`approve()`. Given Google's freshly-read current
comment, `publish()` now distinguishes exactly four cases, checked in
this order, all still inside the SAME pre-write read this method already
performed (no new Google call, no new lock):
  - **A** — equals the NEW `approved_text` -> idempotent success, no
    write issued (unchanged from before GMB-9C).
  - **B** — empty/absent -> proceed to the normal write (unchanged).
  - **C** (GMB-9C) — differs from `approved_text` but exactly equals
    `published_text` -> Google is still showing Sendlo's OWN previous
    publication for this exact attempt; safe to overwrite with the newly
    approved text via the normal write path below, never a `CONFLICT`.
  - **D** — differs from BOTH `approved_text` AND `published_text` (or
    `published_text` is `None`, i.e. never successfully published before)
    -> unconditional `CONFLICT`, exactly as before GMB-9C — Google may be
    showing a foreign, manually-typed, or otherwise external reply that
    must never be silently overwritten.
The comparison is EXACT string equality only — never substring,
normalized, case-insensitive, whitespace-insensitive, token-overlap, or
hash-based (see `published_text`'s own docstring for why: it is meant as
literal proof of Sendlo's own prior write, and any looser comparison
could let a coincidentally-similar foreign reply be overwritten).

`published_text` itself only ever advances inside `_mark_published` — the
single place every successful-publish path (A, B, C, and a `comment ==
approved_text` result from `_reconcile_unknown_outcome`'s post-failure
read) already converges on — set to `current.approved_text`, which is
never mutated during a `publish()` call and is therefore, at every one of
those call sites, exactly the text Google's own state was just confirmed
to match. A failed, conflicted, or still-ambiguous outcome never touches
it, so it always remains the last text actually confirmed published.

`GmbReview`'s own `google_reply_*` columns (already owned by GMB-3's
review-sync) are the single source of truth for "what Google currently
shows" — `publish()` converges them from whatever it just observed (a
pre-write read, the write's own response, or a reconciliation read) via
`GmbReviewRepository.update_google_reply`, so `GET /gmb/reviews/{id}`
reflects a just-published reply immediately, without waiting for GMB-3's
next sync pass. GMB-3's own sync code is untouched — it only ever writes
the SAME columns from its own, separate GET/list calls, so there is no
collision requiring a code change there (see `_reconcile_google_reply`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    AutomationStatus,
    GmbReplyApprovedBy,
    GmbReplyGenerationStatus,
    GmbReplyMode,
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
    GmbReviewNotFoundHold,
    REVIEW_404_HOLDS,
    REVIEW_404_RECOVERABLE_HOLDS,
    next_review_404_hold,
    review_404_recoveries_spent,
)
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.services.ai.input import (
    MAX_BUSINESS_DESCRIPTION_CHARS,
    MAX_REVIEW_TEXT_CHARS,
    GMBReplyGenerationInput,
    truncate_text,
)
from app.services.ai.port import GMBReviewReplyGenerator
from app.services.ai.reply_validation import (
    validate_edited_reply_text,
    validate_reply_output,
    validate_reply_output_for_automation,
)
from app.services.ai.reviewer_name import resolve_reviewer_name
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
    GoogleReviewNotFoundError,
    GoogleReviewReplyNotFoundError,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_ai import AIErrorKind, ProviderError, is_retryable_hint
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
    ValidationException,
)
import app.core.account_restriction as account_restriction
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.event_bus import GmbReplyPublishedEvent
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.reply_generation")


class GoogleReviewUnavailableException(ExternalServiceException):
    """Raised by `publish()` (and, internally, the automation publish) when
    Google answers a review-resource request (`reviews.get` /
    `reviews.updateReply`) with 404. Same 502 status and envelope as every
    other failed publish, with a distinct `error_code` so a client can tell
    "Google would not resolve this review" from a generic upstream failure.
    It does NOT mean the review was deleted — see `GmbReviewNotFoundHold`.
    """

    error_code = "GOOGLE_REVIEW_NOT_FOUND"

# GMB-5: publish is allowed to (re)start from any of these current
# workflow states — APPROVED (first attempt), or PUBLISH_FAILED (retry
# after a definitive failure). PUBLISHED itself is handled as an idempotent
# short-circuit inside `publish()`, not excluded here, so a repeat call
# after success still resolves deterministically. GENERATED/EDITED/CONFLICT
# are deliberately NOT publishable — see `_locked_publishable_draft`.
_PUBLISHABLE_WORKFLOW_STATES = {
    GmbReplyWorkflowStatus.APPROVED.value,
    GmbReplyWorkflowStatus.PUBLISHED.value,
    GmbReplyWorkflowStatus.PUBLISH_FAILED.value,
}

# GMB-4/5: once a draft has moved this far, an AI regeneration must never
# silently replace it — only the owner's own explicit `edit()` call may.
_REGENERATION_LOCKED_WORKFLOW_STATES = {
    GmbReplyWorkflowStatus.APPROVED.value,
    GmbReplyWorkflowStatus.PUBLISHED.value,
    GmbReplyWorkflowStatus.PUBLISH_FAILED.value,
    GmbReplyWorkflowStatus.CONFLICT.value,
}

# GMB-I3-PHASE-2: a reply may be approved ONLY from a fresh, unapproved
# draft — GENERATED (never touched) or EDITED (the owner's own change).
# This is the state-machine gate `approve()` was previously missing
# entirely (it only ever checked, via the SHARED `_locked_current_draft`
# it uses with `edit()`, that SOME current draft existed — never which
# `workflow_status` it was in). Unlike the post-side sibling bug, a reply
# gap here can never lead to a blind/duplicate Google write on its own
# (`publish()`'s reconciliation-before-write is unconditional regardless
# of how the row got to `APPROVED`), but it still let a direct caller
# silently flip `PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT` back to `APPROVED`
# without the owner's own explicit `edit()` — the only sanctioned
# transition out of those states per `GmbReplyWorkflowStatus`'s own
# docstring. `edit()` itself is deliberately left unrestricted (unchanged)
# — see `_locked_current_draft`, still shared by both, untouched here.
_APPROVABLE_WORKFLOW_STATES = {
    GmbReplyWorkflowStatus.GENERATED.value,
    GmbReplyWorkflowStatus.EDITED.value,
}

# The generic "already past the draft stage" approve rejection — deliberately
# distinct from any publish-specific wording (there is none to accidentally
# reuse here — `_locked_publishable_draft`'s own message is about publish
# eligibility, not approval, and would be equally misleading if reused for
# a rejected APPROVE call on a reply that may already be published).
_APPROVE_ALREADY_PAST_DRAFT_MESSAGE = "This reply has already been approved. Edit it to approve a new version."

# GMB-5: the ONE wording `_mark_conflict` already raises when a publish
# attempt finds Google holds a different reply — reused verbatim (not a new
# error code, not new copy) as the CONFLICT-specific approve rejection too,
# so the owner sees identical, already-established recovery guidance no
# matter which button (or which stale client) triggered it.
_REPLY_CONFLICT_MESSAGE = "Google already has a different reply for this review. Edit and re-approve to publish a new one."

# GMB-9F: the exact, locked rating eligibility for AUTOMATIC publishing —
# `star_rating IN (4, 5)`, never `>= 4`, never derived from
# `GmbAutomationSettings.auto_reply_min_rating`/`auto_reply_max_rating`
# (that legacy pair stays exactly what it always was: a display-only range
# with no automation meaning at all — see `GmbAutomationSettings`'s own
# module docstring), and never any rating automation was never explicitly
# told to trust. Checked against every fresh review read (`automate_review`
# re-checks this from scratch each time, never caching a rating across
# calls) — see `GmbReviewRepository.list_eligible_for_automation`'s own
# `.in_((4, 5))` filter for the DB-level mirror of this exact same rule.
_AUTOMATION_ELIGIBLE_RATINGS = (4, 5)

# GMB-9F FIX-1: 1-3 star reviews are ALSO eligible for automation — not
# for auto-publish (that stays `_AUTOMATION_ELIGIBLE_RATINGS` above,
# untouched, still the ONLY set `_automated_publish`'s final recheck and
# the auto-publish dispatch below ever consult), but for an automatically
# GENERATED, never-approved, never-published suggestion left for the
# owner's own manual review — see `_generate_suggestion_automated`.
_AUTOMATION_SUGGESTION_RATINGS = (1, 2, 3)
# The broader "is this rating eligible for automation AT ALL" gate used
# only by `_automation_pre_generation_check`'s initial filter — which of
# the two paths above actually runs is decided separately, per fresh
# review read, in `_automate_review_inner`.
_AUTOMATION_GENERATION_ELIGIBLE_RATINGS = _AUTOMATION_ELIGIBLE_RATINGS + _AUTOMATION_SUGGESTION_RATINGS

# A `reviews.updateReply` 404 gets ONE immediate recovery (short pause, re-read
# the review, re-send the SAME approved reply) before falling back to the
# sync-driven recovery ladder. A fixed constant, not a setting: this is a hard
# bound on Google traffic per publish, not a tunable.
_IMMEDIATE_WRITE_RECOVERY_RETRIES = 1

# `_automation_pre_generation_check`'s sentinel for "there is nothing to
# do" (already published, already conflicted, owned by the owner, or —
# GMB-9K — Google already has a reply on this review from before automation
# ever looked at it) — distinct from `None` ("proceed") and from an actual
# `hold_reason` string ("blocked, and here's why") because this case is not
# an error or a block at all; it simply means automation has nothing left
# to contribute for this review right now, so no attempt row and no hold
# reason should be recorded for it.
_AUTOMATION_NOTHING_TO_DO = "__automation_nothing_to_do__"


def _parse_rfc3339(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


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
        account_repo: GmbAccountRepository,
        oauth_service: GmbOAuthService,
        google_client: GoogleBusinessProfileClient,
        generator: GMBReviewReplyGenerator,
        consent_repo: GmbReplyAutomationConsentRepository,
    ) -> None:
        self._db = db
        self._settings = settings
        self._redis = redis_client
        self._locations = location_repo
        self._reviews = review_repo
        self._contexts = context_repo
        self._automation = automation_repo
        self._attempts = attempt_repo
        self._accounts = account_repo
        self._oauth = oauth_service
        self._google = google_client
        self._generator = generator
        # GMB-9F: the ONLY new constructor dependency this phase adds —
        # required (not defaulted to `None`) so every construction site is
        # forced to wire it explicitly; see `automate_review` below, the
        # only method that reads it. Every existing call site
        # (`app/api/deps.py`, and each test file's own `_make_service`
        # helper) was updated to pass it — see this phase's compatibility
        # notes for the full list.
        self._consents = consent_repo

    # ------------------------------------------------------------------
    async def _load_owned_review(
        self, *, user_id: uuid.UUID, review_id: uuid.UUID
    ) -> tuple[GmbReview, GmbLocation]:
        """The single entry point every reply-workflow operation (get_status,
        generate/regenerate, edit, approve, publish) uses to load its review,
        so it is also the single place the review Content-retention boundary
        is enforced.

        GMB-2/GMB-3 retention note: an expired `GmbReview` row is hard-
        DELETED (not field-nulled — see that model's own docstring), so
        `get_owned_by_user` returning `None` already IS the "review Content
        expired" case GMB-4's own Step 11 asks for.

        GMB-9A FIX-A/B: the retention sweep deletes that row only on its next
        pass, so between expiry and the sweep the row still exists. `now=` is
        the repository's existing expiry filter (the same one the review
        GET/LIST API paths use): a review whose `content_retention_expires_at`
        has passed is treated as absent, raising the same "Review not found"
        as a non-owned or already-deleted review — BEFORE any AI call, Google
        call or token refresh can happen, so an expired review's Content and
        Google resource identifier can never be used after their deadline.
        Nothing is deleted or mutated here; physical deletion stays the
        retention worker's job.

        `now=utcnow()` on the LOCATION lookup (GMB-4 fix): applies the same
        opportunistic Business Profile Content-expiry clearing every other
        GMB-2 read path applies (see `GmbLocationRepository
        ._apply_content_expiry`) — without it, `_build_input` below could
        still see a stale-but-not-yet-cleared `location.display_name` and
        hand it to the AI generator after its retention window has already
        passed. `location.display_name` is only ever a fallback (business
        context's own `business_name` is preferred), so clearing it here
        simply degrades to the existing "our business" fallback — see
        `_build_input`.
        """
        now = utcnow()
        review = await self._reviews.get_owned_by_user(review_id=review_id, user_id=user_id, now=now)
        if review is None:
            raise NotFoundException("Review not found")
        location = await self._locations.get_owned_by_user(
            location_id=review.gmb_location_id, user_id=user_id, now=now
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

        # Cheap gates — outside the lock.
        if not regenerate:
            existing = await self._attempts.get_current(review.id)
            if existing is not None:
                return self._outcome(existing)
        else:
            await self._reject_if_approved(review.id)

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
                await self._release_lock(lock_key)

    async def _run_generation(
        self, review: GmbReview, location: GmbLocation, *, regenerate: bool
    ) -> dict:
        # Re-check inside the lock so two racing "generate" calls can't
        # both create a first attempt, and so a regenerate racing against
        # an in-flight `approve()` sees whichever finished first (both
        # acquire the SAME `gmb-reply-gen:{review_id}` lock — see
        # `edit`/`approve` below).
        if not regenerate:
            existing = await self._attempts.get_current(review.id)
            if existing is not None:
                return self._outcome(existing)
        else:
            await self._reject_if_approved(review.id)

        # GMB-9F: counts only OWNER-origin attempts against the OWNER's own
        # manual cap — previously `count_for_review()` counted every
        # attempt regardless of origin, which (once automation exists)
        # would let a run of AUTOMATION attempts silently exhaust the
        # owner's own manual budget. Behaviorally IDENTICAL for every
        # review that has no automation attempts (every review before this
        # phase, and every review automation never touches) — this is a
        # required, backward-compatible refinement per GMB-9F's explicit
        # "automation must not consume the owner's budget" requirement,
        # not a manual-flow feature change.
        total = await self._attempts.count_for_review_by_origin(review.id, GmbReplyOrigin.OWNER.value)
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
                workflow_status=GmbReplyWorkflowStatus.GENERATED.value,
                # GMB-9C: every attempt `generate()`/`regenerate()` creates
                # is owner-triggered — this is the only creation path that
                # exists in this phase (see `GmbReplyOrigin`'s own docstring).
                origin=GmbReplyOrigin.OWNER.value,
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
        # GMB-9F: both default to the exact pre-existing behavior — every
        # call site before this phase (`_run_generation`'s own, the only
        # one that existed) omits both and gets `OWNER`/`None` exactly as
        # before. `automate_review` below is the only caller that ever
        # passes `origin=AUTOMATION`/a non-`None` `hold_reason`.
        origin: str = GmbReplyOrigin.OWNER.value,
        hold_reason: str | None = None,
    ) -> dict:
        """Persist a FAILED attempt row, COMMIT it (so the failure survives
        the 502), then raise. Mirrors review-service's `_fail`."""
        now = utcnow()
        await self._attempts.create(
            gmb_review_id=review.id,
            gmb_location_id=location.id,
            attempt=attempt,
            status=GmbReplyGenerationStatus.FAILED,
            # GMB-9C: same reasoning as the SUCCEEDED path above — a FAILED
            # attempt is still an owner-triggered `generate()` call, UNLESS
            # `origin` was explicitly overridden (GMB-9F: `automate_review`).
            origin=origin,
            error_kind=error_kind,
            provider=provider,
            model=model,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            failed_at=now,
            # GMB-9F: only ever non-None when `automate_review` passed one.
            hold_reason=hold_reason,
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
    # GMB-4: owner editing / approval — never calls the AI generator, never
    # calls Google. Both share the SAME `gmb-reply-gen:{review_id}` lock
    # `generate()` uses (see module docstring) so an edit/approve can never
    # race a regeneration into an inconsistent `is_current` state (GMB-4
    # Step 18's "approval cannot race with regeneration").
    # ------------------------------------------------------------------
    async def _reject_if_approved(self, gmb_review_id: uuid.UUID) -> None:
        """A regeneration must never silently replace an owner-approved (or
        published/publish-attempted/conflicted) draft (GMB-4 Step 9, GMB-5
        Step 6) — the only sanctioned way out of any of
        `_REGENERATION_LOCKED_WORKFLOW_STATES` is the owner's own explicit
        `edit()` call. Checked both before AND after lock acquisition (see
        `generate`/`_run_generation`), same double-check shape already used
        for the `not regenerate` idempotent gate above."""
        current = await self._attempts.get_current(gmb_review_id)
        if current is not None and current.workflow_status in _REGENERATION_LOCKED_WORKFLOW_STATES:
            raise ConflictException(
                "This reply has already been approved or published. "
                "Edit it explicitly before requesting a new AI draft."
            )

    async def _locked_current_draft(self, review_id: uuid.UUID) -> tuple[GmbReplyGenerationAttempt, str, bool]:
        """Shared acquire-lock-then-fetch-current-draft prelude for `edit`/
        `approve`. Returns `(current_attempt, lock_key, lock_acquired)` —
        caller is responsible for releasing the lock in a `finally:` block,
        same convention `generate()` uses. Raises `ConflictException` if
        the lock is held (a generation/edit/approve is already in flight)
        and `NotFoundException` if there is no draft to act on."""
        lock_key = f"gmb-reply-gen:{review_id}"
        lock_ttl = int(self._settings.gmb_reply_ai_chain_timeout_seconds) + int(
            self._settings.gmb_reply_ai_lock_ttl_margin_seconds
        )
        acquired, backend_ok = await self._acquire_lock(lock_key, lock_ttl)
        if backend_ok and not acquired:
            raise ConflictException("A reply operation is already in progress for this review")
        try:
            current = await self._attempts.get_current(review_id)
        except Exception:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise
        if current is None or current.status != GmbReplyGenerationStatus.SUCCEEDED:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise NotFoundException("No reply draft exists for this review")
        return current, lock_key, (backend_ok and acquired)

    async def _release_lock(self, lock_key: str) -> None:
        try:
            await self._redis.release_idempotency_lock(lock_key)
        except Exception:  # noqa: BLE001 - lock release is best-effort
            pass

    async def edit(self, *, user_id: uuid.UUID, review_id: uuid.UUID, reply_text: str) -> dict:
        """The business owner directly changes the current draft's text.
        This is deliberately the ONLY way a draft moves back out of
        `APPROVED` (see `GmbReplyWorkflowStatus`'s docstring) — an explicit
        owner action, never an implicit side effect of anything else.
        """
        review, _location = await self._load_owned_review(user_id=user_id, review_id=review_id)
        current, lock_key, should_release = await self._locked_current_draft(review.id)
        try:
            ok, reason = validate_edited_reply_text(
                reply_text, max_chars=self._settings.gmb_reply_ai_output_max_chars
            )
            if not ok:
                raise ValidationException(f"Invalid reply text ({reason})")

            current.edited_text = reply_text
            current.edited_at = utcnow()
            current.workflow_status = GmbReplyWorkflowStatus.EDITED.value
            await self._attempts.save(current)
            await self._db.commit()
            logger.info(
                "gmb_reply_generation.edited",
                extra={"review_id": str(review.id), "attempt": current.attempt},
            )
            return self._outcome(current)
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def approve(self, *, user_id: uuid.UUID, review_id: uuid.UUID) -> dict:
        """Freezes the current effective text (the owner's own edit if one
        exists, else the AI's original output) as `approved_text` — "the
        business owner explicitly approved this exact text for the future
        Google publishing operation" (GMB-4 Step 9). Does NOT call Google
        and does NOT extend any Content-retention window — publishing is
        GMB-5's job.

        GMB-I3-PHASE-2: only callable from `GENERATED`/`EDITED` (see
        `_APPROVABLE_WORKFLOW_STATES`) — reaching this method at all from
        `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT` now requires the
        owner's own explicit `edit()` call first, exactly as documented.
        `_locked_current_draft` above is SHARED with `edit()` and is
        deliberately left untouched (still "any status with a draft") —
        this check is `approve()`'s own, applied after that shared prelude
        returns, so `edit()`'s semantics cannot be affected by it."""
        review, _location = await self._load_owned_review(user_id=user_id, review_id=review_id)
        current, lock_key, should_release = await self._locked_current_draft(review.id)
        try:
            if current.workflow_status not in _APPROVABLE_WORKFLOW_STATES:
                if current.workflow_status == GmbReplyWorkflowStatus.CONFLICT.value:
                    raise ConflictException(_REPLY_CONFLICT_MESSAGE)
                raise ConflictException(_APPROVE_ALREADY_PAST_DRAFT_MESSAGE)

            effective_text = current.edited_text if current.edited_text is not None else current.generated_text
            ok, reason = validate_edited_reply_text(
                effective_text or "", max_chars=self._settings.gmb_reply_ai_output_max_chars
            )
            if not ok:  # pragma: no cover - defense in depth; generation/edit already enforce this
                raise ValidationException(f"Cannot approve an invalid reply ({reason})")

            current.approved_text = effective_text
            current.approved_at = utcnow()
            current.workflow_status = GmbReplyWorkflowStatus.APPROVED.value
            # GMB-9C: the owner's own explicit action, same convention as
            # `approved_text`/`approved_at` above — `origin`/`published_text`
            # are deliberately untouched here (see their own docstrings).
            current.approved_by = GmbReplyApprovedBy.OWNER.value
            await self._attempts.save(current)
            await self._db.commit()
            logger.info(
                "gmb_reply_generation.approved",
                extra={"review_id": str(review.id), "attempt": current.attempt},
            )
            return self._outcome(current)
        finally:
            if should_release:
                await self._release_lock(lock_key)

    # ------------------------------------------------------------------
    # GMB-5: publishing — see module docstring for the full reconciliation/
    # idempotency/conflict design. This is the ONLY code path in this
    # codebase that calls `GoogleBusinessProfileClient.update_review_reply`
    # (see `test_gmb_reply_publishing_boundary.py`).
    # ------------------------------------------------------------------
    async def _locked_publishable_draft(
        self, review_id: uuid.UUID
    ) -> tuple[GmbReplyGenerationAttempt, str, bool]:
        """Same acquire-lock-then-fetch prelude as `_locked_current_draft`,
        but requires the current attempt to be in one of
        `_PUBLISHABLE_WORKFLOW_STATES` with a non-empty `approved_text` —
        a merely `GENERATED`/`EDITED` draft, or one already `CONFLICT`ed,
        must never reach Google (GMB-5 Step 2's owner-consent boundary)."""
        lock_key = f"gmb-reply-gen:{review_id}"
        lock_ttl = int(self._settings.gmb_reply_ai_chain_timeout_seconds) + int(
            self._settings.gmb_reply_ai_lock_ttl_margin_seconds
        )
        acquired, backend_ok = await self._acquire_lock(lock_key, lock_ttl)
        if backend_ok and not acquired:
            raise ConflictException("A reply operation is already in progress for this review")
        try:
            current = await self._attempts.get_current(review_id)
        except Exception:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise
        not_publishable = (
            current is None
            or current.status != GmbReplyGenerationStatus.SUCCEEDED
            or current.workflow_status not in _PUBLISHABLE_WORKFLOW_STATES
            or not current.approved_text
        )
        if not_publishable:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise ConflictException("This reply must be approved before it can be published")
        return current, lock_key, (backend_ok and acquired)

    async def publish(self, *, user_id: uuid.UUID, review_id: uuid.UUID) -> dict:
        """Publishes `approved_text` — captured into a local variable
        exactly once below and never re-read from `current` again for the
        rest of this call — to Google as this review's reply. Never
        accepts caller-supplied text; never regenerates; never extends any
        Content-retention window (see module docstring).
        """
        review, location = await self._load_owned_review(user_id=user_id, review_id=review_id)
        current, lock_key, should_release = await self._locked_publishable_draft(review.id)
        try:
            if current.workflow_status == GmbReplyWorkflowStatus.PUBLISHED.value:
                # Idempotent short-circuit (GMB-5 Step 4/16 test #16) — a
                # repeat call after a confirmed publish is deterministic
                # and issues no further Google call at all.
                return self._outcome(current)

            # GMB-4/5 Step 6 immutability: the ONLY text this call will
            # ever send to Google, captured once, before any Google call.
            approved_text = current.approved_text

            account = await self._accounts.get_by_id(location.gmb_account_id)
            if account is None or not account.connected:
                return await self._fail_publish(
                    current, error="Google account is not connected; reconnect before publishing"
                )

            current.publish_attempted_at = utcnow()
            await self._attempts.save(current)
            await self._db.commit()

            try:
                pre_publish_state = await self._fetch_google_review_with_retry(
                    account, review.google_review_resource
                )
            except GoogleReviewNotFoundError as exc:
                return await self._hold_review_not_found(current, review, location, exc, automated=False)
            except (
                GoogleAuthExpiredError,
                GooglePermissionDeniedError,
                GoogleResourceNotFoundError,
                GoogleRateLimitedError,
            ) as exc:
                return await self._fail_publish(current, error=str(exc)[:1000])
            except ExternalServiceException as exc:
                return await self._fail_publish(
                    current, error=f"Could not verify current Google review state: {exc}"[:1000]
                )

            existing_reply = await self._reconcile_from_review_get(review, pre_publish_state)
            # CASE A/D + rejected-reply handling: see `_resolve_existing_reply` (the
            # four-case design in this class's module docstring, unchanged).
            resolved = await self._resolve_existing_reply(
                current, review, existing_reply, approved_text, automated=False
            )
            if resolved is not None:
                return resolved
            # CASE B/C: safe to (over)write with the newly approved text.
            return await self._write_approved_reply(
                current=current, review=review, location=location, account=account,
                approved_text=approved_text, automated=False, stage="initial",
            )
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def _fetch_google_review_with_retry(self, account, review_resource: str) -> dict:
        """One 401-triggered forced-refresh-and-retry, exactly mirroring
        `ReviewSyncService._fetch_page`'s established pattern (GMB-5 Step
        8 — reuse the existing token mechanism, no second refresh
        implementation)."""
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.get_review(access_token=access_token, review_resource=review_resource)
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_reply_publish.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.get_review(access_token=access_token, review_resource=review_resource)

    async def _publish_to_google(self, account, review_resource: str, comment: str) -> dict:
        """Same one-retry-on-401 shape as `_fetch_google_review_with_retry`
        above, for the actual write call."""
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.update_review_reply(
                access_token=access_token, review_resource=review_resource, comment=comment
            )
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_reply_publish.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.update_review_reply(
            access_token=access_token, review_resource=review_resource, comment=comment
        )

    async def _reconcile_unknown_outcome(
        self,
        current: GmbReplyGenerationAttempt,
        review: GmbReview,
        location: GmbLocation,
        account,
        approved_text: str,
        *,
        automated: bool,
    ) -> dict:
        """GMB-5 Step 10: the write's outcome is genuinely unknown (Google
        may have applied it before the failure). Never retries the write
        blindly — performs exactly ONE follow-up read and classifies from
        what it actually observes."""
        try:
            reconciled_state = await self._fetch_google_review_with_retry(account, review.google_review_resource)
        except GoogleReviewNotFoundError as exc:
            return await self._hold_review_not_found(current, review, location, exc, automated=automated)
        except Exception:  # noqa: BLE001 - reconciliation itself failing must not raise/crash the request
            return await self._fail_publish(
                current, error="Publish outcome could not be confirmed after a network failure; please retry"
            )

        reply = await self._reconcile_from_review_get(review, reconciled_state)
        comment = reply.get("comment")
        if comment == approved_text:
            return await self._mark_published(current)
        if not comment:
            return await self._fail_publish(
                current,
                error="Publish outcome could not be confirmed; the write did not appear to apply — safe to retry",
            )
        return await self._mark_conflict(current)

    async def _reconcile_from_review_get(self, review: GmbReview, raw_review: dict) -> dict:
        """Converges `GmbReview`'s Google-reply columns from a full
        `reviews.get` response and returns the embedded `reviewReply`
        sub-object for the caller's own comparison. `reviewReplyUrl` lives
        at the top level of this response shape (unlike `updateReply`'s
        response — see `_reconcile_from_reply_put`)."""
        reply = (raw_review or {}).get("reviewReply") or {}
        await self._reviews.update_google_reply(
            review,
            google_reply_comment=reply.get("comment"),
            google_reply_update_time=_parse_rfc3339(reply.get("updateTime")),
            google_reply_state=reply.get("reviewReplyState"),
            google_policy_violation=reply.get("policyViolation"),
            google_review_reply_url=(raw_review or {}).get("reviewReplyUrl") or review.google_review_reply_url,
        )
        await self._db.commit()
        return reply

    async def _reconcile_from_reply_put(self, review: GmbReview, raw_reply: dict) -> None:
        """Converges `GmbReview`'s Google-reply columns from
        `updateReply`'s own response — just the `ReviewReply` object
        itself, no sibling `reviewReplyUrl` (preserved from whatever was
        last known instead of being cleared)."""
        await self._reviews.update_google_reply(
            review,
            google_reply_comment=raw_reply.get("comment"),
            google_reply_update_time=_parse_rfc3339(raw_reply.get("updateTime")) or utcnow(),
            google_reply_state=raw_reply.get("reviewReplyState"),
            google_policy_violation=raw_reply.get("policyViolation"),
            google_review_reply_url=review.google_review_reply_url,
        )
        await self._db.commit()

    async def _mark_published(self, current: GmbReplyGenerationAttempt) -> dict:
        current.workflow_status = GmbReplyWorkflowStatus.PUBLISHED.value
        current.published_at = utcnow()
        current.publish_error = None
        if current.hold_reason in REVIEW_404_HOLDS or current.hold_reason == "PUBLISH_FAILED":
            # A recovered publish-failure hold (a review-404 rung, or the generic
            # `PUBLISH_FAILED` a pre-fix row still carries) is no longer a hold: it
            # would otherwise label a PUBLISHED reply as "Google didn't confirm".
            current.hold_reason = None
        # GMB-9C: `current.approved_text` is never mutated during a
        # `publish()` call (see that method's own docstring), so at every
        # call site of `_mark_published` it already IS the exact text
        # Google's own state was just confirmed to match — see
        # `published_text`'s own docstring on the model for why this must
        # be an exact copy, not a reference to a value that could later
        # change out from under it.
        current.published_text = current.approved_text
        await self._attempts.save(current)
        await self._enqueue_reply_published(current)
        await self._db.commit()
        logger.info(
            "gmb_reply_publish.published",
            extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt},
        )
        return self._outcome(current)

    async def _enqueue_reply_published(self, current: GmbReplyGenerationAttempt) -> None:
        """Unified Notifications Phase 1: announce the confirmed reply through the outbox, in the
        same transaction that records it. The recipient is the owner of the location's Google
        account now, i.e. the account whose token just published it. Identifiers only."""
        location = await self._locations.get_by_id(current.gmb_location_id)
        account = await self._accounts.get_by_id(location.gmb_account_id) if location is not None else None
        if account is None:
            logger.warning(
                "gmb_reply_publish.event_skipped_no_owner",
                extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt},
            )
            return
        GmbEventOutboxRepository(self._db).enqueue(
            GmbReplyPublishedEvent(
                user_id=str(account.user_id),
                gmb_account_id=str(account.id),
                gmb_location_id=str(location.id),
                gmb_review_id=str(current.gmb_review_id),
                reply_attempt_id=str(current.id),
                origin=current.origin,
            )
        )

    async def _mark_conflict(self, current: GmbReplyGenerationAttempt) -> dict:
        current.workflow_status = GmbReplyWorkflowStatus.CONFLICT.value
        current.publish_error = "Google already has a different reply for this review"
        await self._attempts.save(current)
        await self._db.commit()
        logger.warning(
            "gmb_reply_publish.conflict",
            extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt},
        )
        raise ConflictException(_REPLY_CONFLICT_MESSAGE)

    # ------------------------------------------------------------------
    # Shared publish steps: decide from the review Google currently shows, then
    # write — used by BOTH `publish()` (owner) and `_automated_publish` (scanner),
    # and by the immediate `updateReply`-404 recovery below.
    # ------------------------------------------------------------------
    @staticmethod
    def _reply_is_rejected(reply: dict) -> bool:
        """Google itself reports this reply as rejected: `reviewReplyState ==
        "REJECTED"` or a `policyViolation` on the `ReviewReply`. Only those two
        documented fields count — a merely non-empty reply is not evidence."""
        return reply.get("reviewReplyState") == "REJECTED" or bool(reply.get("policyViolation"))

    async def _resolve_existing_reply(
        self,
        current: GmbReplyGenerationAttempt,
        review: GmbReview,
        existing_reply: dict,
        approved_text: str,
        *,
        automated: bool,
    ) -> dict | None:
        """The pre-write decision from the reply Google currently shows (the
        CASE A/B/C/D design in this class's module docstring). Returns the
        outcome when the attempt is now `PUBLISHED`; raises for a conflict or a
        rejected reply; returns `None` when it is safe to write.

        - CASE A (exact text match): idempotently satisfied — NO write — unless
          Google reports that reply as REJECTED / policy-violating, in which case
          it is NOT published: `GOOGLE_REPLY_REJECTED`, an owner-action hold that
          is never retried and never regenerated.
        - CASE D (a different reply that is not Sendlo's own last publication):
          never overwritten -> `CONFLICT` (an owner replacing their own text may
          proceed past a reply Google reports as REJECTED: it is not shown).
        """
        existing_comment = existing_reply.get("comment")
        if existing_comment == approved_text:
            if self._reply_is_rejected(existing_reply):
                current.hold_reason = GmbReviewNotFoundHold.REJECTED.value
                await self._attempts.save(current)
                return await self._fail_publish(
                    current,
                    error="Google reports this reply as rejected (policy). Edit the reply and publish again.",
                )
            return await self._mark_published(current)
        if existing_comment and existing_comment != current.published_text:
            if not automated and self._reply_is_rejected(existing_reply):
                return None
            if automated:
                current.hold_reason = "GOOGLE_REPLY_EXISTS"
                await self._attempts.save(current)
            return await self._mark_conflict(current)
        return None

    async def _write_approved_reply(
        self,
        *,
        current: GmbReplyGenerationAttempt,
        review: GmbReview,
        location: GmbLocation,
        account,
        approved_text: str,
        automated: bool,
        stage: str,
    ) -> dict:
        """`updateReply` with the SAME approved text, then Google's own response
        must confirm it (an HTTP 200 alone never suffices — GMB-5 Step 11).

        `stage` is `"initial"` or `"immediate_retry"` (the one write of the
        immediate recovery). A `reviews.updateReply` 404 on an `"initial"` write
        gets ONE immediate recovery unless this is an automation run that is
        already on the sync-driven ladder (that run IS the recovery; it must not
        multiply Google traffic). Everything else is unchanged from before this
        was factored out of `publish()`/`_automated_publish`."""
        try:
            published_reply = await self._publish_to_google(account, review.google_review_resource, approved_text)
        except GoogleReviewReplyNotFoundError as exc:
            on_ladder = current.hold_reason in REVIEW_404_RECOVERABLE_HOLDS
            if stage == "initial" and _IMMEDIATE_WRITE_RECOVERY_RETRIES > 0 and not (automated and on_ladder):
                return await self._recover_reply_write_404(
                    current=current, review=review, location=location, account=account,
                    approved_text=approved_text, automated=automated, write_exc=exc,
                )
            return await self._hold_review_not_found(
                current, review, location, exc, automated=automated,
                recovery_stage="immediate_retry_failed" if stage == "immediate_retry" else None,
            )
        except GoogleReviewNotFoundError as exc:
            return await self._hold_review_not_found(current, review, location, exc, automated=automated)
        except (
            GoogleAuthExpiredError,
            GooglePermissionDeniedError,
            GoogleResourceNotFoundError,
            GoogleRateLimitedError,
        ) as exc:
            if automated:
                current.hold_reason = "PUBLISH_FAILED"
                await self._attempts.save(current)
            return await self._fail_publish(current, error=str(exc)[:1000])
        except ExternalServiceException:
            # GMB-5 Step 10: genuinely ambiguous outcome (transport error,
            # timeout, unclassified 5xx, or malformed 200) — reconcile via a read
            # rather than blindly retrying the write.
            return await self._reconcile_unknown_outcome(
                current, review, location, account, approved_text, automated=automated
            )

        await self._reconcile_from_reply_put(review, published_reply)
        published_comment = published_reply.get("comment")
        reply_state = published_reply.get("reviewReplyState")
        policy_violation = published_reply.get("policyViolation")
        if published_comment != approved_text or policy_violation or reply_state == "REJECTED":
            # GMB-5 Step 11: Google's own returned state must confirm the exact
            # approved text was accepted, unmodified, un-rejected.
            detail = "policy violation" if policy_violation else f"reviewReplyState={reply_state!r}"
            rejected = bool(policy_violation) or reply_state == "REJECTED"
            in_recovery_chain = stage == "immediate_retry" or current.hold_reason in REVIEW_404_RECOVERABLE_HOLDS
            if rejected and in_recovery_chain:
                # The recovered write was itself rejected: the same text would be
                # rejected again — owner-action, never retried/regenerated.
                current.hold_reason = GmbReviewNotFoundHold.REJECTED.value
                await self._attempts.save(current)
            elif automated:
                current.hold_reason = "PUBLISH_FAILED"
                await self._attempts.save(current)
            return await self._fail_publish(current, error=f"Google did not confirm the reply as submitted ({detail})")

        return await self._mark_published(current)

    async def _recovery_backoff(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def _recover_reply_write_404(
        self,
        *,
        current: GmbReplyGenerationAttempt,
        review: GmbReview,
        location: GmbLocation,
        account,
        approved_text: str,
        automated: bool,
        write_exc: GoogleReviewReplyNotFoundError,
    ) -> dict:
        """The ONE immediate recovery of `reviews.get` = 200 -> `reviews.updateReply`
        = 404 (Google lists and lets Sendlo read the review, yet refused the write):

            short pause -> re-read the review (CURRENT canonical resource) ->
              same approved text already shown  -> PUBLISHED, NO second write
              a different business reply        -> CONFLICT (never overwritten)
              reply reported REJECTED           -> owner-action hold, no retry
              no reply                          -> re-send the SAME approved text once

        Runs inside the lock the caller already holds (the fail-closed automation
        lock / the manual publish lock), so two workers cannot both recover the
        same attempt; the pause is short and fixed (`gmb_reply_write_404_recovery_
        delay_seconds`). No AI, no new attempt, no approval change. If the re-read
        fails or the retried write 404s again, the attempt falls back to the
        existing sync-driven ladder (`_hold_review_not_found`, which also requests
        the fresh review sync)."""
        log_extra = {
            "gmb_review_id": str(review.id),
            "gmb_location_id": str(location.id),
            "attempt": current.attempt,
            "operation": "UPDATE_REPLY",
            "recovery_stage": "immediate",
        }
        logger.info("gmb_reply_publish.reply_write_recovery_started", extra=log_extra)
        await self._recovery_backoff(self._settings.gmb_reply_write_404_recovery_delay_seconds)
        # The sync worker may have refreshed the canonical resource meanwhile.
        await self._db.refresh(review)
        try:
            state = await self._fetch_google_review_with_retry(account, review.google_review_resource)
        except GoogleReviewNotFoundError:
            logger.info("gmb_reply_publish.reply_write_recovery_finished", extra={**log_extra, "outcome": "read_404"})
            return await self._hold_review_not_found(
                current, review, location, write_exc, automated=automated, recovery_stage="immediate_read_failed"
            )
        except ExternalServiceException:
            logger.info(
                "gmb_reply_publish.reply_write_recovery_finished", extra={**log_extra, "outcome": "read_failed"}
            )
            return await self._hold_review_not_found(
                current, review, location, write_exc, automated=automated, recovery_stage="immediate_read_failed"
            )

        existing_reply = await self._reconcile_from_review_get(review, state)
        existing_comment = existing_reply.get("comment")
        read_extra = {
            **log_extra,
            "operation": "GET_REVIEW",
            "google_reply_present": bool(existing_comment),
            "google_reply_matches_approved": existing_comment == approved_text,
            "google_reply_state": existing_reply.get("reviewReplyState"),
            "google_policy_violation_present": bool(existing_reply.get("policyViolation")),
        }
        logger.info("gmb_reply_publish.reply_write_recovery_read", extra=read_extra)
        try:
            resolved = await self._resolve_existing_reply(
                current, review, existing_reply, approved_text, automated=automated
            )
        except ConflictException:
            logger.info("gmb_reply_publish.reply_write_recovery_finished", extra={**log_extra, "outcome": "conflict"})
            raise
        except ExternalServiceException:
            logger.info("gmb_reply_publish.reply_write_recovery_finished", extra={**log_extra, "outcome": "rejected"})
            raise
        if resolved is not None:
            logger.info(
                "gmb_reply_publish.reply_write_recovery_finished",
                extra={**log_extra, "outcome": "published_existing_reply"},
            )
            return resolved
        try:
            result = await self._write_approved_reply(
                current=current, review=review, location=location, account=account,
                approved_text=approved_text, automated=automated, stage="immediate_retry",
            )
        except ExternalServiceException:
            logger.info(
                "gmb_reply_publish.reply_write_recovery_finished",
                extra={**log_extra, "outcome": "held", "hold_reason": current.hold_reason},
            )
            raise
        logger.info("gmb_reply_publish.reply_write_recovery_finished", extra={**log_extra, "outcome": "published"})
        return result

    # ------------------------------------------------------------------
    # Review-resource 404 (GET review / updateReply) — see
    # `GmbReviewNotFoundHold`. A 404 here is NOT proof the review is gone,
    # so this never deletes, never touches retention or the review's
    # identity, and NEVER causes another AI generation or attempt row: the
    # already-approved text stays on the SAME attempt.
    # ------------------------------------------------------------------
    async def _hold_review_not_found(
        self,
        current: GmbReplyGenerationAttempt,
        review: GmbReview,
        location: GmbLocation,
        exc: GoogleReviewNotFoundError,
        *,
        automated: bool,
        recovery_stage: str | None = None,
    ) -> dict:
        # `automated` comes from the CALL SITE (the scanner's `_automated_publish`
        # vs. the owner's `publish()`), never from `current.origin`: an owner
        # retrying an AUTOMATION-origin attempt (e.g. a pre-fix `PUBLISH_FAILED`
        # row) is a manual action and must neither consume nor advance
        # automation's recovery ladder.
        prior = current.hold_reason
        on_ladder = prior in REVIEW_404_RECOVERABLE_HOLDS
        first_stage = (
            GmbReviewNotFoundHold.READ.value if exc.operation == "GET_REVIEW" else GmbReviewNotFoundHold.REPLY.value
        )
        recovery_run_failed = automated and on_ladder
        if recovery_run_failed:
            # A scanner recovery run (fresh sync -> re-GET -> same approved text)
            # failed again: exactly one rung along the ladder, whichever call
            # 404'd this time (so mixed read/write 404s cannot ping-pong).
            hold = next_review_404_hold(prior)
        elif not automated and (on_ladder or prior == GmbReviewNotFoundHold.PERSISTENT.value):
            hold = prior  # a manual retry never moves (or resets) the ladder
        else:
            hold = first_stage
        exhausted = hold == GmbReviewNotFoundHold.PERSISTENT.value

        current.workflow_status = GmbReplyWorkflowStatus.PUBLISH_FAILED.value
        current.hold_reason = hold
        current.publish_error = (
            f"Google could not find this review ({exc.operation}, 404). It may be temporarily unavailable "
            + (
                "through the Business Profile API; Sendlo will re-check after a later review sync."
                if automated and not exhausted
                else "through the Business Profile API; you can retry publishing later."
            )
        )
        await self._attempts.save(current)
        # Reconciliation goes through the EXISTING review-sync worker. A write (P2)
        # 404 forces a fresh sync even when the review was in the latest one:
        # being listed does not prove `updateReply` is ready for it. Recovery
        # runs and exhausted attempts never request one (natural cadence only),
        # so there is at most one outstanding request per failure.
        reconciliation_requested = (
            False
            if recovery_run_failed or exhausted
            else await self._request_review_resync(review, location, force=exc.operation == "UPDATE_REPLY")
        )
        await self._db.commit()
        logger.warning(
            "gmb_reply_publish.review_not_found",
            extra={
                "gmb_review_id": str(review.id),
                "gmb_location_id": str(location.id),
                "operation": exc.operation,
                "attempt": current.attempt,
                "origin": current.origin,
                "recovery_attempt": review_404_recoveries_spent(prior) + (1 if recovery_run_failed else 0),
                "hold_reason": hold,
                "reconciliation_requested": reconciliation_requested,
                "recovery_stage": recovery_stage,
                "outcome": "exhausted" if exhausted else "held",
            },
        )
        raise GoogleReviewUnavailableException(f"Publishing the reply failed: {current.publish_error}")

    async def _request_review_resync(
        self, review: GmbReview, location: GmbLocation, *, force: bool = False
    ) -> bool:
        """Asks the EXISTING review-sync worker (the only place that lists
        and upserts reviews — no second reconciliation implementation) to sync
        this location early, by making it due now (idempotent: a location that
        is already due is left alone, so requests never pile up; the sync's own
        page cap and PARTIAL/FAILED handling are untouched, and an incomplete
        walk is never read as "review gone").

        Not forced (a read 404): skipped when the review was already returned by
        the location's latest successful sync — re-listing would just return
        the same resource, so the normal cadence is the reconciliation.
        Forced (a write 404): always requested, because a review being LISTED
        says nothing about whether `updateReply` is ready for it; the fresh
        sync is what makes `last_synced_at` move past the failed publish and
        hands the recovery run the current canonical `google_review_resource`."""
        latest = location.last_review_sync_at
        if (
            not force
            and latest is not None
            and review.last_synced_at is not None
            and review.last_synced_at >= latest
        ):
            return False
        now = utcnow()
        if location.next_review_sync_at is not None and location.next_review_sync_at > now:
            location.next_review_sync_at = now
            await self._locations.save(location)
        return True

    @staticmethod
    def _is_recoverable_review_404_hold(current: GmbReplyGenerationAttempt | None, review: GmbReview) -> bool:
        """True when an AUTOMATION attempt is held on a review-404 rung of its
        recovery ladder (`REVIEW_404_RECOVERABLE_HOLDS`) and a LATER successful
        sync has since returned the review (`last_synced_at` moved past the
        failed publish) — the only reactivation condition, so recovery runs are
        spaced by the sync cadence and never happen on every worker poll.
        Mirrored in SQL by `GmbReviewRepository.list_eligible_for_automation`."""
        return (
            current is not None
            and current.origin == GmbReplyOrigin.AUTOMATION.value
            and current.hold_reason in REVIEW_404_RECOVERABLE_HOLDS
            and current.workflow_status
            in (GmbReplyWorkflowStatus.PUBLISH_FAILED.value, GmbReplyWorkflowStatus.APPROVED.value)
            and current.approved_by == GmbReplyApprovedBy.AUTOMATION_RULE.value
            and current.approved_text is not None
            and current.publish_attempted_at is not None
            and review.last_synced_at is not None
            and review.last_synced_at > current.publish_attempted_at
        )

    async def _resume_automated_publish_after_review_404(
        self, *, review: GmbReview, location: GmbLocation, current: GmbReplyGenerationAttempt
    ) -> dict:
        """Re-runs the publish of the SAME approved attempt (no AI call, no new
        attempt row, same approved text) through the unchanged final-recheck +
        reconciliation path — which re-reads the review (current canonical
        resource, refreshed by the sync that made this run due) BEFORE any
        write, so a reply that already landed is recognised as success (exact
        text match) and a different business reply is a conflict; only "no
        reply" reaches the write. `hold_reason` stays on its rung while it
        runs, which is how a failing run is recognised and moved one rung along
        the ladder by `_hold_review_not_found`."""
        recovery_attempt = review_404_recoveries_spent(current.hold_reason) + 1
        log_extra = {
            "gmb_review_id": str(review.id),
            "attempt": current.attempt,
            "operation": "RECOVERY_PUBLISH",
            "recovery_attempt": recovery_attempt,
            "reconciliation_completed": True,  # gated on `last_synced_at > publish_attempted_at`
        }
        logger.info("gmb_reply_automation.review_404_recovery_started", extra=log_extra)
        current.workflow_status = GmbReplyWorkflowStatus.APPROVED.value
        await self._attempts.save(current)
        await self._db.commit()
        try:
            result = await self._automated_publish(review=review, location=location, current=current)
        except ConflictException:
            logger.info("gmb_reply_automation.review_404_recovery_finished", extra={**log_extra, "outcome": "conflict"})
            raise
        except ExternalServiceException:
            logger.info(
                "gmb_reply_automation.review_404_recovery_finished",
                extra={**log_extra, "outcome": "held_again", "hold_reason": current.hold_reason},
            )
            raise
        outcome = "published" if current.workflow_status == GmbReplyWorkflowStatus.PUBLISHED.value else "held"
        logger.info("gmb_reply_automation.review_404_recovery_finished", extra={**log_extra, "outcome": outcome})
        return result

    async def _fail_publish(self, current: GmbReplyGenerationAttempt, *, error: str) -> dict:
        current.workflow_status = GmbReplyWorkflowStatus.PUBLISH_FAILED.value
        current.publish_error = error
        await self._attempts.save(current)
        await self._db.commit()
        logger.warning(
            "gmb_reply_publish.failed",
            extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt, "error": error},
        )
        raise ExternalServiceException(f"Publishing the reply failed: {error}")

    # ------------------------------------------------------------------
    # GMB-9F: unattended automatic review-reply generation, validation,
    # approval and publishing — locked product/architecture decision: this
    # project continues to use Sendlo's own single, existing Google Cloud
    # OAuth project/client for every workspace (no per-customer projects,
    # no OAuth architecture change — see the GMB-9F preflight note in the
    # phase report). Explicit per-location consent (GMB-9D,
    # `GmbReplyAutomationConsent`) is the sole authorization source; OAuth
    # authorization alone is never treated as automation consent.
    #
    # `automate_review` is the ONLY code path in this codebase that may
    # create an `origin=AUTOMATION` attempt or set
    # `approved_by=AUTOMATION_RULE` — it is triggered EXCLUSIVELY by
    # `app/workers/reply_automation_worker.py`'s periodic DB-backed
    # scanner, never by an HTTP route, never by a RabbitMQ event (this
    # project deliberately does not use `gmb.review.discovered` for
    # automation — see the worker's own module docstring). It NEVER calls
    # `generate`/`edit`/`approve`/`publish` (all owner-consent, HTTP-
    # triggered, and fail-OPEN on a Redis outage by design — see their own
    # docstrings) and never fakes an owner HTTP action; it reuses their
    # shared PRIMITIVES (`_build_input`, `_fetch_google_review_with_retry`,
    # `_publish_to_google`, `_reconcile_*`, `_mark_published`,
    # `_mark_conflict`, `_fail_publish`, `_fail`) with its OWN control
    # flow, its OWN fail-CLOSED lock (`_acquire_lock_fail_closed` — never
    # the fail-open `_acquire_lock` every owner-triggered method above
    # uses, see that method's own docstring for exactly why an unattended
    # caller must never get fail-open treatment), and its OWN, STRICTER
    # safety validation (`validate_reply_output_for_automation`).
    #
    # Eligibility (re-verified from a FRESH database read, never a
    # caller-supplied object, both before generating and again immediately
    # before the Google write — see `_automation_final_prepublish_recheck`
    # below):
    #   1. The location's `GmbAutomationSettings.reply_mode == 'AUTO_4_5'`.
    #   2. An ACTIVE `GmbReplyAutomationConsent` exists for the location
    #      (`GmbReplyAutomationConsent.is_active`) — revoked or
    #      not-yet-effective consent means automation must not act, full
    #      stop.
    #   3. `review.star_rating in (4, 5)` exactly — see
    #      `_AUTOMATION_ELIGIBLE_RATINGS`'s own docstring.
    #   4. The review has not exceeded its Content-retention window.
    #   5. The review's CURRENT attempt (if any) is not OWNER-owned, not
    #      `PUBLISHED`, and not `CONFLICT` — see
    #      `_automation_pre_generation_check`.
    # A 4/5-star review with NO comment (rating-only) is fully eligible —
    # `_build_input`/the existing generator/validator already treat an
    # absent `review_text` correctly (never inventing detail for it; see
    # `_check_generic_response`'s own "no meaningful review detail ->
    # never flagged generic" rule) — no rating-only special case was
    # needed anywhere in this phase. A review that existed before consent
    # was granted is equally eligible — eligibility never compares
    # `review.google_create_time`/`content_retention_expires_at` against
    # `consent.effective_from` in any way; the EXISTING backlog is
    # intentionally processed (see the phase report's product-decisions
    # section), bounded per cycle by
    # `Settings.gmb_reply_automation_per_location_max_per_cycle`.
    #
    # No grace period: on success, generation, the stricter automation
    # safety check, automatic approval, and the actual Google publish
    # write all happen inside ONE continuous hold of the SAME
    # `gmb-reply-gen:{review_id}` lock every owner-triggered method uses —
    # there is no window in which a merely-approved-but-unpublished
    # automation attempt is left sitting, and no separate "automation
    # approve" step an owner (or a second automation pass) could observe
    # or interleave with.
    #
    # GMB-9F FIX-1: 1-3 star reviews ARE selected by the scanner and DO
    # reach this class (`GmbReviewRepository.list_eligible_for_automation`
    # now includes them) — but never this specific method. `automate_review`
    # dispatches a 1-3★ review to `_generate_suggestion_automated` instead
    # (generate + validate only), which has no call anywhere in it to
    # `_automated_publish`, no `approved_by=AUTOMATION_RULE`, and no
    # `workflow_status=APPROVED`. Nothing in this codebase EVER
    # auto-publishes a 1-3 star reply, and `_automated_publish`'s own
    # rating re-check (`_AUTOMATION_ELIGIBLE_RATINGS`, still exactly
    # `(4, 5)`, unchanged) remains a defensive backstop even though the
    # dispatch above already makes it unreachable for a 1-3★ review in
    # practice. A 1-3★ draft — whether from the owner's own manual
    # `generate()` or from `_generate_suggestion_automated` — is an
    # ordinary `GENERATED` draft awaiting the owner's own `approve()` +
    # `publish()`, exactly like any other draft.
    async def automate_review(self, *, review_id: uuid.UUID, location_id: uuid.UUID) -> dict:
        """The scanner's entry point for exactly one candidate review.
        Never raises — every exception this call's own machinery can
        produce (including the ones `_mark_conflict`/`_fail_publish`/
        `_fail` themselves raise, by design, for the owner-facing HTTP
        callers) is caught here and converted into a plain result dict, so
        one review's failure can never crash the worker's batch (the
        worker's own `return_exceptions=True` gather is a second,
        redundant safety net for a genuinely unexpected bug — this is the
        primary one)."""
        try:
            return await self._automate_review_inner(review_id=review_id, location_id=location_id)
        except RateLimitException as exc:
            # Only ever raised BEFORE any row is created (the attempt-cap
            # check) — never read from a persisted row, since there is
            # none for this specific rejection.
            logger.info(
                "gmb_reply_automation.held_rate_limited", extra={"gmb_review_id": str(review_id), "detail": str(exc)}
            )
            return {"status": "held", "hold_reason": "MAX_ATTEMPTS_EXCEEDED", "review_id": str(review_id)}
        except (ConflictException, ExternalServiceException) as exc:
            # `_mark_conflict`/`_fail_publish`/`_fail` (all reused as-is
            # from the manual flow) already persisted the SPECIFIC
            # `hold_reason` on the attempt row before raising this
            # exception — read it back rather than re-guessing a generic
            # one here, so the reported reason is always exactly what the
            # database itself records.
            hold_reason = await self._read_back_hold_reason(review_id, default="PUBLISH_FAILED")
            logger.info(
                "gmb_reply_automation.held", extra={"gmb_review_id": str(review_id), "hold_reason": hold_reason, "detail": str(exc)}
            )
            return {"status": "held", "hold_reason": hold_reason, "review_id": str(review_id)}
        except Exception:  # noqa: BLE001 - automation must never crash the scanner
            logger.exception("gmb_reply_automation.unexpected_error", extra={"gmb_review_id": str(review_id)})
            hold_reason = await self._read_back_hold_reason(review_id, default="GENERATION_FAILED")
            return {"status": "held", "hold_reason": hold_reason, "review_id": str(review_id)}

    async def _read_back_hold_reason(self, review_id: uuid.UUID, *, default: str) -> str:
        """Best-effort: the just-persisted attempt's own `hold_reason`,
        already set by whichever of `_fail`/`_fail_publish`/
        `_mark_conflict` raised — falling back to `default` only when
        there is no row to read at all (a pre-generation rejection).
        `get_latest` (by attempt NUMBER), not `get_current` — a `_fail`-
        created FAILED row is never made current (see that method's own
        docstring), so `get_current` would miss it entirely and silently
        fall through to `default` for exactly the case that most needs
        the specific reason."""
        try:
            latest = await self._attempts.get_latest(review_id)
        except Exception:  # noqa: BLE001 - never let the fallback read itself crash the handler
            return default
        if latest is not None and latest.hold_reason:
            return latest.hold_reason
        return default

    async def _automate_review_inner(self, *, review_id: uuid.UUID, location_id: uuid.UUID) -> dict:
        now = utcnow()
        review = await self._reviews.get_by_id(review_id, now=now)
        if review is None:
            return {"status": "held", "hold_reason": "REVIEW_EXPIRED", "review_id": str(review_id)}
        location = await self._locations.get_by_id(location_id, now=now)
        if location is None:
            return {"status": "held", "hold_reason": "LOCATION_UNAVAILABLE", "review_id": str(review_id)}

        hold = await self._automation_pre_generation_check(review=review, location=location, now=now)
        if hold == _AUTOMATION_NOTHING_TO_DO:
            return {"status": "skipped", "review_id": str(review_id)}
        if hold is not None:
            return {"status": "held", "hold_reason": hold, "review_id": str(review_id)}

        # GMB-9E/9F: fail-CLOSED — an unattended caller must never treat a
        # Redis outage as "safe to proceed" (see `_acquire_lock_fail_closed`'s
        # own docstring for the exact contrast with `_acquire_lock`).
        lock_key = f"gmb-reply-gen:{review.id}"
        lock_ttl = int(self._settings.gmb_reply_ai_chain_timeout_seconds) + int(
            self._settings.gmb_reply_ai_lock_ttl_margin_seconds
        )
        if not await self._acquire_lock_fail_closed(lock_key, lock_ttl):
            logger.warning("gmb_reply_automation.lock_unavailable", extra={"gmb_review_id": str(review.id)})
            return {"status": "held", "hold_reason": "REDIS_UNAVAILABLE", "review_id": str(review_id)}
        try:
            # Re-check inside the lock — same double-check convention
            # `_run_generation` already uses for the manual flow.
            now = utcnow()
            hold = await self._automation_pre_generation_check(review=review, location=location, now=now)
            if hold == _AUTOMATION_NOTHING_TO_DO:
                return {"status": "skipped", "review_id": str(review_id)}
            if hold is not None:
                return {"status": "held", "hold_reason": hold, "review_id": str(review_id)}
            # GMB-9F FIX-1: dispatch on the review's CURRENT (just re-read,
            # inside the lock) rating — 4-5★ takes the existing, UNCHANGED
            # generate->validate->auto-approve->publish path;
            # 1-3★ takes the NEW generate->validate-only suggestion path
            # (never approved, never published — see
            # `_generate_suggestion_automated`'s own docstring). Nothing
            # else about either path's own internals changes based on this
            # dispatch — it is purely "which of the two existing/new
            # methods to call."
            if review.star_rating in _AUTOMATION_ELIGIBLE_RATINGS:
                held_current = await self._attempts.get_current(review.id)
                if self._is_recoverable_review_404_hold(held_current, review):
                    # Review-404 recovery: re-publish the SAME approved
                    # attempt once — never a new generation.
                    return await self._resume_automated_publish_after_review_404(
                        review=review, location=location, current=held_current
                    )
                return await self._generate_validate_approve_publish_automated(review=review, location=location)
            return await self._generate_suggestion_automated(review=review, location=location)
        finally:
            await self._release_lock(lock_key)

    async def _automation_pre_generation_check(
        self, *, review: GmbReview, location: GmbLocation, now: datetime
    ) -> str | None:
        """Cheap gates evaluated BEFORE any generation attempt (and again,
        identically, immediately after lock acquisition). Returns a
        `hold_reason` to report — no attempt row is created for a
        pre-generation hold, since there is nothing generated yet to
        attach one to; the review simply falls out of the scanner's own
        live eligibility query on its own the moment the underlying
        condition changes (consent re-granted, rating corrected, etc.), so
        no separate audit row is needed for this category — the
        sentinel `_AUTOMATION_NOTHING_TO_DO` (see its own docstring), or
        `None` to proceed.

        GMB-9K: this method (called BOTH before lock acquisition and again,
        identically, immediately after — see `_automate_review_inner`) is
        the second, in-lock-hold layer of the Google-reply-exists exclusion
        `GmbReviewRepository.list_eligible_for_automation` already applies
        at scan time. It exists here for the exact same reason every other
        condition in this method is re-checked twice: the scanner's read is
        a snapshot that can go stale in the window between selection and
        this call actually running (e.g. a second worker pass, or simple
        wall-clock delay under load) — never because the DB-synced signal
        itself is more trustworthy than the scanner's.

        This is DELIBERATELY NOT the same thing as the live pre-publish
        `GOOGLE_REPLY_EXISTS` check inside `_automated_publish` (4-5★ path
        only, CASE D of the existing owner-replace reconciliation — see
        that method's own docstring). That check reads Google directly, at
        the last possible moment, and exists specifically to catch a reply
        that appears AFTER this exact check already passed — a case this
        DB-only guard structurally cannot see (`review.google_reply_comment`
        only advances on the next review-sync pass, or the next publish
        attempt's own reconciliation read). Both checks are required, each
        for a different failure window; neither replaces the other.
        """
        if not location.enabled or location.google_location_resource is None:
            return "LOCATION_UNAVAILABLE"
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            return "LOCATION_UNAVAILABLE"

        automation_settings = await self._automation.get_or_create_default(location.id)
        if automation_settings.reply_mode != GmbReplyMode.AUTO_4_5.value:
            return "CONSENT_NOT_EFFECTIVE"
        consent = await self._consents.get_active(location.id, now=now)
        if consent is None:
            return "CONSENT_REVOKED"

        # GMB-9F FIX-1: broadened to (1,2,3,4,5) — 1-3★ is now ALSO
        # generation-eligible (suggestion-only, see
        # `_generate_suggestion_automated`); which of the two paths
        # actually runs is decided separately, in `_automate_review_inner`,
        # against `_AUTOMATION_ELIGIBLE_RATINGS` specifically (still
        # exactly `(4, 5)`, untouched) — this gate only asks "is
        # automation allowed to do ANYTHING at all with this rating."
        if review.star_rating not in _AUTOMATION_GENERATION_ELIGIBLE_RATINGS:
            return "RATING_CHANGED"
        if review.content_retention_expires_at <= now:
            return "REVIEW_EXPIRED"

        # GMB-9K: Google already has a reply on this review, per the last
        # review-sync (or last publish-reconciliation) read — applies to
        # BOTH the 4-5★ auto-publish path and the 1-3★ suggestion path
        # identically (one automation-level rule, not two competing
        # implementations — see this method's own docstring above). No
        # extra query: `review` is already loaded by the caller, this is a
        # plain in-memory attribute read. `_AUTOMATION_NOTHING_TO_DO`
        # (never a `hold_reason` string) is deliberate: this is not a
        # failure, a hold, or the existing publish-time `GOOGLE_REPLY_EXISTS`
        # conflict — no attempt row is created for it, so there is nothing
        # to attach a persisted hold reason to, exactly like the
        # owner-owned/already-terminal cases below.
        current = await self._attempts.get_current(review.id)
        if review.google_reply_comment is not None and not self._is_recoverable_review_404_hold(current, review):
            # Exception: an attempt on a review-404 recovery rung. A synced reply
            # there may be Sendlo's OWN reply that landed despite the 404 — the
            # recovery run's fresh GET must reconcile it (exact match ->
            # PUBLISHED, different reply -> the existing conflict), so it must
            # not be skipped here.
            logger.info(
                "gmb_reply_automation.skipped_existing_google_reply",
                extra={"gmb_review_id": str(review.id), "gmb_location_id": str(location.id)},
            )
            return _AUTOMATION_NOTHING_TO_DO

        if current is not None:
            if current.origin != GmbReplyOrigin.AUTOMATION.value:
                # Owner-owned — automation must NEVER touch a review the
                # owner has already started working on manually (edited,
                # approved, published, or even just regenerated), see the
                # phase's "owner edit race" protection.
                return _AUTOMATION_NOTHING_TO_DO
            if current.hold_reason in REVIEW_404_HOLDS and not self._is_recoverable_review_404_hold(current, review):
                # Held on a review-resource 404 and no later sync has
                # returned the review yet (or the one recovery publish
                # already failed): nothing for automation to do — and above
                # all, no new AI generation.
                return _AUTOMATION_NOTHING_TO_DO
            if review.star_rating in _AUTOMATION_ELIGIBLE_RATINGS:
                # 4-5★ auto-publish path — UNCHANGED from before this fix.
                if current.workflow_status in (
                    GmbReplyWorkflowStatus.PUBLISHED.value,
                    GmbReplyWorkflowStatus.CONFLICT.value,
                ):
                    # PUBLISHED: already done. CONFLICT: Google-side
                    # conflict from an earlier automation attempt —
                    # requires the owner's own explicit edit + re-approve
                    # to resolve (exactly the same recovery path GMB-5
                    # already established for a manual CONFLICT), never
                    # silently retried by automation itself.
                    return _AUTOMATION_NOTHING_TO_DO
                # Otherwise (GENERATED — possibly held, APPROVED,
                # PUBLISH_FAILED, or a FAILED attempt with no
                # workflow_status at all): a prior AUTOMATION attempt that
                # did not reach a terminal success/conflict state —
                # eligible for a fresh retry attempt, bounded by
                # `gmb_reply_automation_max_attempts_per_review` below.
            else:
                # GMB-9F FIX-1: 1-3★ suggestion path — there is no
                # "PUBLISHED"/"CONFLICT" to reach here at all (this path
                # never publishes), so "already done" instead means "a
                # draft already exists" — a SUCCEEDED attempt (whether or
                # not it passed the validator; see
                # `_generate_suggestion_automated`'s own `hold_reason`
                # handling) is a real, owner-visible suggestion already
                # sitting for review and is never silently regenerated.
                # Only a FAILED attempt (nothing was ever produced) is
                # retried.
                if current.status == GmbReplyGenerationStatus.SUCCEEDED:
                    return _AUTOMATION_NOTHING_TO_DO
        return None

    async def _generate_validate_approve_publish_automated(
        self, *, review: GmbReview, location: GmbLocation
    ) -> dict:
        """Runs entirely inside the caller's lock hold. Mirrors
        `_run_generation`'s generation shape, but: `origin=AUTOMATION`,
        its OWN attempt-cap (`gmb_reply_automation_max_attempts_per_review`,
        counted via `count_for_review_by_origin` so it never shares a
        budget with the owner's manual cap), a snapshot of the review's
        OWN rating/revision at generation time (for the final recheck),
        the STRICTER automation-only safety validator, automatic approval,
        then an immediate publish — no separate step, no gap the owner (or
        another worker pass) could observe."""
        automation_total = await self._attempts.count_for_review_by_origin(
            review.id, GmbReplyOrigin.AUTOMATION.value
        )
        if automation_total >= self._settings.gmb_reply_automation_max_attempts_per_review:
            raise RateLimitException("Automation attempt limit reached for this review")

        attempt_number = await self._attempts.next_attempt(review.id)
        inp = await self._build_input(review, location)
        # GMB-9F: captured as plain values BEFORE the (potentially slow)
        # AI call below — never re-read from `review` afterward, so a
        # concurrent update to the SAME in-memory row (this session's own
        # identity map reflecting a fresh read done elsewhere) can never
        # retroactively change what this attempt believes it was
        # generated against. The final pre-publish recheck compares these
        # frozen values against a genuinely FRESH re-read of the review.
        review_revision_snapshot = review.google_update_time
        star_rating_snapshot = review.star_rating

        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.gmb_reply_ai_chain_timeout_seconds + 5.0,
            )
        except NotImplementedError as exc:
            logger.warning("gmb_reply_automation.provider_unconfigured", extra={"gmb_review_id": str(review.id)})
            raise ExternalServiceException("AI reply generation is not available") from exc
        except ProviderError as exc:
            if exc.kind is AIErrorKind.NO_PROVIDER:
                logger.warning("gmb_reply_automation.no_provider", extra={"gmb_review_id": str(review.id)})
                raise ExternalServiceException("AI reply generation is not available") from exc
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - explicit for clarity
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind="TIMEOUT", provider=None, model=None, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )
        except Exception as exc:  # noqa: BLE001 - any other failure -> FAILED row, held
            kind = _classify_provider_error(exc)
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind=kind, provider=None, model=None, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )

        # GMB-9F owner-edit race, closed at its narrowest point: the AI call
        # above is the one genuinely slow step in this whole method, so it
        # is the real window in which an owner action (or, in a Redis-
        # outage window, a second worker pass) could claim this review
        # while we were generating. Re-checking here, BEFORE this
        # attempt is ever created or made current, means the owner's own
        # row is never demoted by `set_current` below no matter what —
        # this attempt is abandoned outright (nothing persisted, no
        # attempt number consumed in the database) rather than risking a
        # duplicate-attempt-number collision or silently overwriting the
        # owner's work.
        guard = await self._attempts.get_current(review.id)
        if guard is not None and guard.origin != GmbReplyOrigin.AUTOMATION.value:
            logger.info(
                "gmb_reply_automation.abandoned_owner_claimed_mid_generation",
                extra={"gmb_review_id": str(review.id)},
            )
            return {"status": "skipped", "review_id": str(review.id)}

        text = (result.text or "").strip()
        # GMB-9F: the STRICTER, automation-only safety check — layered on
        # top of the SAME standard validation every manual generation
        # already ran through inside `self._generator.generate()` (the
        # router's own `validate` callback, `validate_reply_output`
        # itself — a rejection there already surfaced as a `ProviderError`
        # above, before reaching here at all). See `validate_reply_output_
        # for_automation`'s own docstring.
        safety_ok, safety_reason = validate_reply_output_for_automation(text, inp)
        now = utcnow()
        row = await self._attempts.create(
            gmb_review_id=review.id,
            gmb_location_id=location.id,
            attempt=attempt_number,
            status=GmbReplyGenerationStatus.SUCCEEDED,
            workflow_status=GmbReplyWorkflowStatus.GENERATED.value,
            origin=GmbReplyOrigin.AUTOMATION.value,
            generated_text=text,
            generated_text_char_count=len(text),
            provider=result.provider,
            model=result.model,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            succeeded_at=now,
            # GMB-9F: frozen at generation time — the final pre-publish
            # recheck compares these against a FRESH read of the review to
            # detect the rating-change/review-content-change races.
            review_revision_snapshot=review_revision_snapshot,
            star_rating_snapshot=star_rating_snapshot,
            hold_reason=None if safety_ok else "VALIDATION_FAILED",
        )
        await self._attempts.set_current(review.id, row)
        await self._db.commit()

        if not safety_ok:
            logger.info(
                "gmb_reply_automation.validation_blocked",
                extra={"gmb_review_id": str(review.id), "attempt": attempt_number, "reason": safety_reason},
            )
            return self._outcome(row) | {"status": "held", "hold_reason": "VALIDATION_FAILED"}

        # --- automatic approval — no owner action, never `approve()` ---
        row.approved_text = text
        row.approved_at = utcnow()
        row.workflow_status = GmbReplyWorkflowStatus.APPROVED.value
        row.approved_by = GmbReplyApprovedBy.AUTOMATION_RULE.value
        await self._attempts.save(row)
        await self._db.commit()
        logger.info(
            "gmb_reply_automation.approved", extra={"gmb_review_id": str(review.id), "attempt": attempt_number}
        )

        # --- immediate publish — no grace period ---
        return await self._automated_publish(review=review, location=location, current=row)

    # ------------------------------------------------------------------
    # GMB-9F FIX-1: the 1-3★ suggestion path. Generate + validate ONLY —
    # by construction, there is no call to `_automated_publish` (or
    # anything that calls Google) anywhere in this method, and no code
    # path that sets `approved_text`/`approved_by`/`workflow_status=
    # APPROVED` either. A 1-3★ review is drafted for the owner's own
    # manual review exactly like any other AI-generated draft — the only
    # difference from a plain owner-triggered `generate()` draft is
    # `origin=AUTOMATION` (so it is auditable as automation's own work and
    # counted against automation's own attempt cap, never the owner's).
    #
    # Validation: `validate_reply_output` (the STANDARD/manual-path
    # validator — the same one the router's own `validate` callback
    # already applies inside `self._generator.generate()` for a real
    # provider) is applied explicitly here too, as an extra, independently
    # testable layer — NOT `validate_reply_output_for_automation` (the
    # STRICTER, automation-only gate used by the 4-5★ path above), which
    # exists specifically to protect an UNATTENDED Google write this
    # method never performs; applying it here would reject perfectly
    # legitimate owner-grounded suggestions for no protective reason (see
    # that validator's own docstring). A validation failure still leaves a
    # real `GENERATED` draft (with `hold_reason="VALIDATION_FAILED"`) for
    # the owner to see and edit — never silently discarded.
    # ------------------------------------------------------------------
    async def _generate_suggestion_automated(self, *, review: GmbReview, location: GmbLocation) -> dict:
        automation_total = await self._attempts.count_for_review_by_origin(
            review.id, GmbReplyOrigin.AUTOMATION.value
        )
        if automation_total >= self._settings.gmb_reply_automation_max_attempts_per_review:
            raise RateLimitException("Automation attempt limit reached for this review")

        attempt_number = await self._attempts.next_attempt(review.id)
        inp = await self._build_input(review, location)
        # Same "capture before the AI call, never re-read from `review`
        # afterward" convention as the 4-5★ path above.
        review_revision_snapshot = review.google_update_time
        star_rating_snapshot = review.star_rating

        try:
            result = await asyncio.wait_for(
                self._generator.generate(inp),
                timeout=self._settings.gmb_reply_ai_chain_timeout_seconds + 5.0,
            )
        except NotImplementedError as exc:
            logger.warning(
                "gmb_reply_automation.provider_unconfigured", extra={"gmb_review_id": str(review.id)}
            )
            raise ExternalServiceException("AI reply generation is not available") from exc
        except ProviderError as exc:
            if exc.kind is AIErrorKind.NO_PROVIDER:
                logger.warning("gmb_reply_automation.no_provider", extra={"gmb_review_id": str(review.id)})
                raise ExternalServiceException("AI reply generation is not available") from exc
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind=exc.kind.value, provider=exc.provider, model=exc.model, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - explicit for clarity
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind="TIMEOUT", provider=None, model=None, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )
        except Exception as exc:  # noqa: BLE001 - any other failure -> FAILED row, held
            kind = _classify_provider_error(exc)
            return await self._fail(
                review, location, inp, attempt_number,
                error_kind=kind, provider=None, model=None, cause=exc,
                origin=GmbReplyOrigin.AUTOMATION.value, hold_reason="GENERATION_FAILED",
            )

        # Same owner-edit-race guard as the 4-5★ path — never demote an
        # owner's own concurrent attempt, whatever this review's rating.
        guard = await self._attempts.get_current(review.id)
        if guard is not None and guard.origin != GmbReplyOrigin.AUTOMATION.value:
            logger.info(
                "gmb_reply_automation.abandoned_owner_claimed_mid_generation",
                extra={"gmb_review_id": str(review.id)},
            )
            return {"status": "skipped", "review_id": str(review.id)}

        text = (result.text or "").strip()
        # The STANDARD validator only — see this method's own docstring
        # for why the stricter automation-only one does not apply here.
        ok, reason = validate_reply_output(text, inp)
        row = await self._attempts.create(
            gmb_review_id=review.id,
            gmb_location_id=location.id,
            attempt=attempt_number,
            status=GmbReplyGenerationStatus.SUCCEEDED,
            workflow_status=GmbReplyWorkflowStatus.GENERATED.value,
            origin=GmbReplyOrigin.AUTOMATION.value,
            generated_text=text,
            generated_text_char_count=len(text),
            provider=result.provider,
            model=result.model,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            input_hash=_hash_input(inp),
            input_snapshot=_redacted_snapshot(inp),
            succeeded_at=utcnow(),
            review_revision_snapshot=review_revision_snapshot,
            star_rating_snapshot=star_rating_snapshot,
            hold_reason=None if ok else "VALIDATION_FAILED",
            # NEVER approved, NEVER published — no `approved_text`,
            # `approved_at`, `approved_by`, or `publish_*` field is ever
            # set anywhere in this method.
        )
        await self._attempts.set_current(review.id, row)
        await self._db.commit()

        if not ok:
            logger.info(
                "gmb_reply_automation.suggestion_validation_blocked",
                extra={"gmb_review_id": str(review.id), "attempt": attempt_number, "reason": reason},
            )
            return self._outcome(row) | {"status": "held", "hold_reason": "VALIDATION_FAILED"}

        logger.info(
            "gmb_reply_automation.suggestion_generated",
            extra={"gmb_review_id": str(review.id), "attempt": attempt_number, "star_rating": star_rating_snapshot},
        )
        return self._outcome(row) | {"status": "suggested"}

    async def _automated_publish(
        self, *, review: GmbReview, location: GmbLocation, current: GmbReplyGenerationAttempt
    ) -> dict:
        """The mandatory FINAL PRE-PUBLISH RECHECK, immediately followed by
        the SAME reconciliation-before-write logic `publish()` uses (CASE
        A/B/C/D — see that method's own docstring; unchanged, reused
        as-is). Every one of the ten items GMB-9F requires is checked here
        against a FRESH database/Google read, not the (possibly stale by
        now — an AI generation call can take real wall-clock time) objects
        this call was handed:

          1. Active consent (re-fetched).                    -> #1 below
          2. `reply_mode == AUTO_4_5` (re-fetched).           -> #2 below
          3. Rating still 4/5 (re-fetched review).            -> #3 below
          4. Review not expired (re-fetched review).          -> #3 below
          5. Current attempt still valid (still `is_current`, -> #4 below
             still this exact row).
          6. Approval content not replaced by owner (still
             `origin=AUTOMATION`/`approved_by=AUTOMATION_RULE`
             on the CURRENT row).                             -> #4 below
          7. Review revision unchanged since generation
             (`google_update_time` snapshot comparison).      -> #3 below
          8. No foreign Google reply (the pre-write read +
             CASE A/B/C/D, unchanged from `publish()`).       -> #5 below
          9. Google account/location usable (re-fetched).     -> #2 below
         10. Redis lock genuinely held — satisfied structurally: this
             method only ever runs inside `_automate_review_inner`'s
             continuous hold of the fail-CLOSED lock (`_acquire_lock_
             fail_closed`) that call already verified was ACTUALLY
             acquired (not merely "proceed unguarded" — contrast
             `_acquire_lock`'s fail-open contract) before ever reaching
             here; nothing releases it early.
         11. Owner's account not restricted (H1 / M2-B: fresh gate read
             after generation; RESTRICTED or UNKNOWN -> hold). -> #11 below,
             and again immediately before the write.

        A failure of ANY item below means ZERO Google writes — the
        Google-reaching call (`_publish_to_google`) is the LAST statement
        in this method, after every other check.
        """
        approved_text = current.approved_text
        now = utcnow()

        # #1 — consent revocation race: generate -> revoke -> publish
        # attempt must be zero writes.
        consent = await self._consents.get_active(location.id, now=now)
        if consent is None:
            return await self._hold_automated_attempt(current, "CONSENT_REVOKED")

        # #2 — reply_mode + account/location usability, all fresh.
        automation_settings = await self._automation.get_or_create_default(location.id)
        if automation_settings.reply_mode != GmbReplyMode.AUTO_4_5.value:
            return await self._hold_automated_attempt(current, "CONSENT_NOT_EFFECTIVE")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected or location.google_location_resource is None:
            return await self._hold_automated_attempt(current, "LOCATION_UNAVAILABLE")

        # #3 — rating-change race, review-expiry, and review-content-change
        # race, all against a FRESH review read (never the one this call
        # was handed, which may now be stale).
        fresh_review = await self._reviews.get_by_id(review.id, now=now)
        if fresh_review is None:
            return await self._hold_automated_attempt(current, "REVIEW_EXPIRED")
        if fresh_review.star_rating not in _AUTOMATION_ELIGIBLE_RATINGS:
            return await self._hold_automated_attempt(current, "RATING_CHANGED")
        if fresh_review.google_update_time != current.review_revision_snapshot:
            return await self._hold_automated_attempt(current, "REVIEW_CHANGED")

        # #4 — owner-edit race / current-attempt-still-valid: nobody
        # (owner or a second automation pass) replaced this exact
        # approved attempt while generation/validation were running.
        latest_current = await self._attempts.get_current(review.id)
        if (
            latest_current is None
            or latest_current.id != current.id
            or latest_current.workflow_status != GmbReplyWorkflowStatus.APPROVED.value
            or latest_current.approved_by != GmbReplyApprovedBy.AUTOMATION_RULE.value
        ):
            return await self._hold_automated_attempt(current, "REVIEW_CHANGED")

        # #11 — H1 / M2-B: the owner's account restriction, AFTER the AI
        # generation (the worker's per-item check ran before it, and a
        # generation can take up to the AI chain timeout) and before any
        # Google call. Checked again immediately before the write below.
        restriction_hold = await self._owner_restriction_hold(current, account)
        if restriction_hold is not None:
            return restriction_hold

        # #8 — no foreign Google reply: the exact SAME pre-write read +
        # CASE A/B/C/D reconciliation `publish()` uses, unchanged.
        current.publish_attempted_at = utcnow()
        await self._attempts.save(current)
        await self._db.commit()

        try:
            pre_publish_state = await self._fetch_google_review_with_retry(account, review.google_review_resource)
        except GoogleReviewNotFoundError as exc:
            return await self._hold_review_not_found(current, review, location, exc, automated=True)
        except (
            GoogleAuthExpiredError,
            GooglePermissionDeniedError,
            GoogleResourceNotFoundError,
            GoogleRateLimitedError,
        ) as exc:
            current.hold_reason = "PUBLISH_FAILED"
            await self._attempts.save(current)
            return await self._fail_publish(current, error=str(exc)[:1000])
        except ExternalServiceException as exc:
            current.hold_reason = "PUBLISH_FAILED"
            await self._attempts.save(current)
            return await self._fail_publish(
                current, error=f"Could not verify current Google review state: {exc}"[:1000]
            )

        existing_reply = await self._reconcile_from_review_get(review, pre_publish_state)
        existing_comment = existing_reply.get("comment")
        if current.hold_reason in REVIEW_404_RECOVERABLE_HOLDS:
            logger.info(
                "gmb_reply_automation.review_404_recovery_read",
                extra={
                    "gmb_review_id": str(review.id),
                    "attempt": current.attempt,
                    "operation": "GET_REVIEW",
                    "google_reply_present": bool(existing_comment),
                    "google_reply_matches_approved": existing_comment == approved_text,
                    "google_reply_state": existing_reply.get("reviewReplyState"),
                },
            )

        resolved = await self._resolve_existing_reply(
            current, review, existing_reply, approved_text, automated=True
        )
        if resolved is not None:
            return resolved  # CASE A (published) — CASE D / rejected raise
        # CASE B (empty) / CASE C (== published_text): safe to write.
        # H1 / M2-B: the restriction once more, immediately before the Google write.
        restriction_hold = await self._owner_restriction_hold(current, account)
        if restriction_hold is not None:
            return restriction_hold
        return await self._write_approved_reply(
            current=current, review=review, location=location, account=account,
            approved_text=approved_text, automated=True, stage="initial",
        )

    async def _owner_restriction_hold(self, current: GmbReplyGenerationAttempt, account) -> dict | None:
        """H1 / M2-B: None when the owner is ALLOW. RESTRICTED (open deletion request, deletion lock, or deleted
        within the tombstone window) and UNKNOWN both refuse the automated publish: no Google call, no new
        attempt, `workflow_status` unchanged — only `hold_reason` records why (`ACCOUNT_RESTRICTED` /
        `RESTRICTION_UNKNOWN`), via the same final-recheck hold every other check here uses."""
        state = await account_restriction.restriction_gate.state(account.user_id)
        if state is RestrictionState.ALLOW:
            return None
        return await self._hold_automated_attempt(
            current, "ACCOUNT_RESTRICTED" if state is RestrictionState.RESTRICTED else "RESTRICTION_UNKNOWN"
        )

    async def _hold_automated_attempt(self, current: GmbReplyGenerationAttempt, hold_reason: str) -> dict:
        """Records a final-recheck hold on the already-created (GENERATED/
        APPROVED) automation attempt WITHOUT any Google write and WITHOUT
        changing `workflow_status` — the attempt is left exactly as it
        was (an ordinary owner-reviewable draft, or an approved-but-
        unpublished one) with `hold_reason` set, never silently
        discarded."""
        current.hold_reason = hold_reason
        await self._attempts.save(current)
        await self._db.commit()
        logger.info(
            "gmb_reply_automation.final_recheck_held",
            extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt, "hold_reason": hold_reason},
        )
        return self._outcome(current) | {"status": "held", "hold_reason": hold_reason}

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
        # GMB-9B: the reviewer name is vetted exactly ONCE, here. From this
        # point on `reviewer_display_name` means "safe to address the
        # reviewer by" (or None) for the prompt, the template provider, the
        # validator and the redacted snapshot alike. Review text and the
        # business description are bounded here too, so all of those see the
        # same bounded text. Photo, media, timestamps and Google identifiers
        # are deliberately never read into the input.
        return GMBReplyGenerationInput(
            review_text=truncate_text(review.comment, MAX_REVIEW_TEXT_CHARS),
            star_rating=review.star_rating,
            reviewer_display_name=resolve_reviewer_name(
                review.reviewer_display_name, review.reviewer_anonymous
            ),
            business_name=business_name,
            business_description=truncate_text(
                context.description if context else None, MAX_BUSINESS_DESCRIPTION_CHARS
            ),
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
        # GMB-4: the "current" text is whatever the owner sees/would
        # approve right now — their own edit if one exists, else the AI's
        # original output. `approved_text`/`approved_at` are exposed
        # separately as the frozen historical record of the last approval
        # (see `GmbReplyGenerationAttempt`'s module docstring) — they can
        # differ from `reply_text` if the owner edited again afterward.
        effective_text = row.edited_text if row.edited_text is not None else row.generated_text
        return {
            "status": status,
            "reply": {
                "attempt": row.attempt,
                "reply_text": effective_text,
                "char_count": len(effective_text) if effective_text is not None else row.generated_text_char_count,
                "provider": row.provider,
                "model": row.model,
                "created_at": row.created_at,
                "workflow_status": row.workflow_status,
                "edited_at": row.edited_at,
                "approved_text": row.approved_text,
                "approved_at": row.approved_at,
                "published_at": row.published_at,
                "publish_error": row.publish_error,
                # GMB-9C: provenance — see `GmbReplyGenerationAttempt`'s own
                # module docstring.
                "origin": row.origin,
                "approved_by": row.approved_by,
                "published_text": row.published_text,
                # GMB-9F: why an AUTOMATION attempt did not reach
                # PUBLISHED — always `None` for an OWNER attempt or a
                # fully-succeeded one (see `hold_reason`'s own docstring
                # on the model).
                "hold_reason": row.hold_reason,
            }
            if status == "ready"
            else None,
        }

    async def _acquire_lock(self, key: str, ttl: int) -> tuple[bool, bool]:
        """Returns (acquired, backend_ok). On backend error, proceed
        unguarded — the partial-unique index is the backstop.

        This fail-OPEN policy is deliberate and stays exactly as it is:
        every caller of this method (`generate`/`edit`/`approve`/`publish`)
        is a manual, owner-triggered HTTP request, where a human is right
        there to notice and retry if two requests happen to race during a
        Redis outage — see `_acquire_lock_fail_closed` below for why an
        UNATTENDED caller must never get this same treatment."""
        try:
            got = await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001
            logger.warning("gmb_reply_generation.lock_backend_unavailable", extra={"key": key})
            return True, False

    async def _acquire_lock_fail_closed(self, key: str, ttl: int) -> bool:
        """GMB-9E: NOT called anywhere in this codebase yet — this phase is
        validation-only. Reserved for GMB-9F's automation path, which
        `_acquire_lock` above is structurally unsafe for: that method
        returns `(True, False)` on a Redis error, i.e. "proceed as if the
        lock were acquired" — correct for a manual, human-initiated
        request (see its own docstring), but exactly backwards for an
        UNATTENDED one. A future automation worker/scanner that reused
        `_acquire_lock` would treat "Redis is unreachable" as "safe to
        auto-publish," letting a genuine backend outage silently defeat
        the one thing standing between two racing automatic-publish
        attempts.

        This method fixes that by construction: it returns a single
        `bool`, `True` only when the lock was actually, verifiably
        acquired. Any failure to reach Redis — the exact same exception
        `_acquire_lock` treats as "proceed" — is treated here as "did not
        acquire," full stop; the caller must not proceed. No behavior of
        any EXISTING manual endpoint changes by this method's mere
        presence: nothing calls it, and `_acquire_lock` is untouched.
        """
        try:
            return bool(await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl))
        except Exception:  # noqa: BLE001
            logger.warning("gmb_reply_generation.lock_backend_unavailable_fail_closed", extra={"key": key})
            return False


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
        # GMB-9B: True iff a sanitized, usable reviewer name was supplied to
        # the generator (never the name itself). Neither the review text,
        # the reviewer name nor the business description is stored here.
        "reviewer_name_used": bool(inp.reviewer_display_name),
        "has_description": bool(inp.business_description),
        "forbidden_topics_count": len(inp.forbidden_topics),
        "preferred_phrases_count": len(inp.preferred_phrases),
        "has_sign_off": bool(inp.sign_off),
        "has_escalation_contact": bool(inp.escalation_contact),
        "language": inp.language,
        "max_chars": inp.max_chars,
    }
