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
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
)
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.services.ai.input import (
    MAX_BUSINESS_DESCRIPTION_CHARS,
    MAX_REVIEW_TEXT_CHARS,
    GMBReplyGenerationInput,
    truncate_text,
)
from app.services.ai.port import GMBReviewReplyGenerator
from app.services.ai.reply_validation import validate_edited_reply_text
from app.services.ai.reviewer_name import resolve_reviewer_name
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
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
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.reply_generation")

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
            # attempt is still an owner-triggered `generate()` call.
            origin=GmbReplyOrigin.OWNER.value,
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
            existing_comment = existing_reply.get("comment")

            if existing_comment == approved_text:
                # CASE A / GMB-5 Step 3/4: Google already has exactly this
                # text — idempotently satisfied, no write needed at all.
                return await self._mark_published(current)
            if existing_comment and existing_comment != current.published_text:
                # CASE D / GMB-5 Step 3: a DIFFERENT reply exists that is
                # NOT Sendlo's own last confirmed publication for THIS
                # attempt (a foreign/manual/external reply — or
                # `published_text` is still `None`, meaning no prior
                # publication of this attempt is known at all) — never
                # silently overwritten. The owner must edit + re-approve
                # (the same explicit-transition mechanism that already
                # governs leaving APPROVED) before retrying. See this
                # class's own module docstring ("owner-replace publishing")
                # for the full four-case design and why this is an EXACT
                # string comparison.
                return await self._mark_conflict(current)
            # CASE B (`existing_comment` empty/absent) or CASE C
            # (`existing_comment == current.published_text` — Google is
            # still showing exactly what SENDLO itself last published for
            # this attempt): safe to (over)write with the newly approved
            # text below.
            try:
                published_reply = await self._publish_to_google(
                    account, review.google_review_resource, approved_text
                )
            except (
                GoogleAuthExpiredError,
                GooglePermissionDeniedError,
                GoogleResourceNotFoundError,
                GoogleRateLimitedError,
            ) as exc:
                return await self._fail_publish(current, error=str(exc)[:1000])
            except ExternalServiceException:
                # GMB-5 Step 10: genuinely ambiguous outcome (transport
                # error, timeout, unclassified 5xx, or malformed 200) —
                # reconcile via a read rather than blindly retrying the
                # write.
                return await self._reconcile_unknown_outcome(current, review, account, approved_text)

            await self._reconcile_from_reply_put(review, published_reply)
            published_comment = published_reply.get("comment")
            reply_state = published_reply.get("reviewReplyState")
            policy_violation = published_reply.get("policyViolation")
            if published_comment != approved_text or policy_violation or reply_state == "REJECTED":
                # GMB-5 Step 11: an HTTP 200 alone is never sufficient —
                # Google's own returned state must actually confirm the
                # exact approved text was accepted, unmodified, un-rejected.
                detail = "policy violation" if policy_violation else f"reviewReplyState={reply_state!r}"
                return await self._fail_publish(
                    current, error=f"Google did not confirm the reply as submitted ({detail})"
                )

            return await self._mark_published(current)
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
        self, current: GmbReplyGenerationAttempt, review: GmbReview, account, approved_text: str
    ) -> dict:
        """GMB-5 Step 10: the write's outcome is genuinely unknown (Google
        may have applied it before the failure). Never retries the write
        blindly — performs exactly ONE follow-up read and classifies from
        what it actually observes."""
        try:
            reconciled_state = await self._fetch_google_review_with_retry(account, review.google_review_resource)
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
        # GMB-9C: `current.approved_text` is never mutated during a
        # `publish()` call (see that method's own docstring), so at every
        # call site of `_mark_published` it already IS the exact text
        # Google's own state was just confirmed to match — see
        # `published_text`'s own docstring on the model for why this must
        # be an exact copy, not a reference to a value that could later
        # change out from under it.
        current.published_text = current.approved_text
        await self._attempts.save(current)
        await self._db.commit()
        logger.info(
            "gmb_reply_publish.published",
            extra={"gmb_review_id": str(current.gmb_review_id), "attempt": current.attempt},
        )
        return self._outcome(current)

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
