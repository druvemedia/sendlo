"""Persistence for `GmbReview`. No Google API calls, no event publishing —
those are `review_sync_service.py`'s job (GMB-3) and, for the one Google
WRITE call this codebase makes, `gmb_reply_generation_service.py`'s job
(GMB-5). This repository's only responsibilities are the race-safe upsert
(the idempotency source of truth), ownership-scoped reads, the content-
retention deletion sweep, and (GMB-5) converging the same Google-reply
columns from a source other than a full review-sync pass.
"""

import uuid
from datetime import datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.enums import (
    REVIEW_404_HOLDS,
    REVIEW_404_RECOVERABLE_HOLDS,
    GmbReplyApprovedBy,
    GmbReplyGenerationStatus,
    GmbReplyOrigin,
    GmbReplyWorkflowStatus,
)
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.review_repository")


class GmbReviewRepository:
    """CRUD access to the `gmb.gmb_reviews` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_location_and_google_id(
        self, gmb_location_id: uuid.UUID, google_review_id: str
    ) -> GmbReview | None:
        stmt = select(GmbReview).where(
            GmbReview.gmb_location_id == gmb_location_id,
            GmbReview.google_review_id == google_review_id,
        )
        return await self._session.scalar(stmt)

    async def _get_locked(self, gmb_location_id: uuid.UUID, google_review_id: str) -> GmbReview | None:
        stmt = (
            select(GmbReview)
            .where(
                GmbReview.gmb_location_id == gmb_location_id,
                GmbReview.google_review_id == google_review_id,
            )
            .with_for_update()
        )
        return await self._session.scalar(stmt)

    def _set_fields(self, review: GmbReview, **fields) -> None:
        for key, value in fields.items():
            setattr(review, key, value)

    @staticmethod
    def _log_if_resource_refreshed(review: GmbReview, fields: dict) -> None:
        """A sync returned the SAME logical review (same `google_review_id`) under a
        different Google resource name — the canonical resource was refreshed on the
        existing row (no duplicate). Observability only, and only ids that are safe to
        log: never the resource string itself."""
        new_resource = fields.get("google_review_resource")
        if new_resource and review.google_review_resource and review.google_review_resource != new_resource:
            logger.info(
                "gmb_review.canonical_resource_refreshed",
                extra={"gmb_review_id": str(review.id), "gmb_location_id": str(review.gmb_location_id)},
            )

    async def upsert_from_google(
        self,
        *,
        gmb_location_id: uuid.UUID,
        google_review_id: str,
        google_update_time: datetime,
        **fields,
    ) -> tuple[GmbReview, bool, bool]:
        """Insert-or-update one review. Returns `(review, is_new, changed)`.

        `changed` means "Google's `updateTime` differs from what we had
        stored" — the sole signal `review_sync_service.py` uses to decide
        whether to publish `gmb.review.discovered`. `is_new` is always
        `changed=True` too (a brand-new review is definitionally a change).

        Race safety: the whole upsert runs inside a SAVEPOINT
        (`begin_nested`), not the outer transaction — a location sync
        processes many reviews in one DB session/transaction, so a
        unique-constraint collision on THIS review (e.g. a concurrent
        manual + scheduled sync racing for the same location) must only
        undo this one row, not every review already upserted earlier in
        the same pass. On collision, the SAVEPOINT rolls back
        automatically and we retry as a plain update against the row the
        other transaction just committed — mirrors
        `GmbAccountRepository.upsert_by_google_user_id`'s race handling,
        adapted for the per-row (not per-batch) granularity this needs.
        """
        try:
            async with self._session.begin_nested():
                existing = await self._get_locked(gmb_location_id, google_review_id)
                is_new = existing is None
                review = existing or GmbReview(
                    gmb_location_id=gmb_location_id, google_review_id=google_review_id
                )
                if is_new:
                    self._session.add(review)
                else:
                    self._log_if_resource_refreshed(review, fields)
                changed = is_new or review.google_update_time != google_update_time
                self._set_fields(review, google_update_time=google_update_time, **fields)
                await self._session.flush()
        except IntegrityError:
            existing = await self.get_by_location_and_google_id(gmb_location_id, google_review_id)
            if existing is None:
                raise
            review = existing
            is_new = False
            self._log_if_resource_refreshed(review, fields)
            changed = review.google_update_time != google_update_time
            self._set_fields(review, google_update_time=google_update_time, **fields)
            await self._session.flush()

        return review, is_new, changed

    async def update_google_reply(
        self,
        review: GmbReview,
        *,
        google_reply_comment: str | None,
        google_reply_update_time: datetime | None,
        google_reply_state: str | None,
        google_policy_violation: dict | None,
        google_review_reply_url: str | None,
    ) -> None:
        """GMB-5: converges the SAME Google-reply columns
        `upsert_from_google` already owns, from a source other than a full
        review-sync pass — a pre-publish read, a publish response, or a
        post-timeout reconciliation read (see
        `GmbReplyGenerationService.publish`). Never touches any other
        column: not `comment`/`star_rating`/any other Content field, not
        `content_retention_expires_at` (GMB-5 does not extend retention —
        see that field's own docstring), not `reply_state` (Sendlo's own
        workflow field on this same row, untouched by Google's reply
        state). Callers pass the CURRENT value of a field they don't have
        fresh data for (e.g. `updateReply`'s response carries no
        `reviewReplyUrl`) rather than omitting it — this method always
        sets every field it's given, same convention as
        `upsert_from_google`/`_set_fields`.
        """
        review.google_reply_comment = google_reply_comment
        review.google_reply_update_time = google_reply_update_time
        review.google_reply_state = google_reply_state
        review.google_policy_violation = google_policy_violation
        review.google_review_reply_url = google_review_reply_url
        await self._session.flush()

    async def get_by_id(self, review_id: uuid.UUID, *, now: datetime | None = None) -> GmbReview | None:
        """GMB-9F: an UNSCOPED-by-user lookup — the automation worker acts
        on a review by id directly (it is not an HTTP request on behalf of
        a specific user), so `get_owned_by_user`'s ownership join doesn't
        apply here. Mirrors `GmbLocationRepository.get_by_id`'s own
        `now=` convention: when given, a review whose Content-retention
        window has already passed is treated as absent, same reasoning as
        `get_owned_by_user`."""
        review = await self._session.get(GmbReview, review_id)
        if review is not None and now is not None and review.content_retention_expires_at <= now:
            return None
        return review

    async def list_eligible_for_automation(
        self,
        gmb_location_id: uuid.UUID,
        *,
        now: datetime,
        limit: int,
        max_automation_attempts: int | None = None,
    ) -> list[GmbReview]:
        """GMB-9F (FIX-1 broadened this to two rating bands): candidate
        reviews for the automation scanner within ONE already-eligible
        location (consent/`reply_mode` are checked by the CALLER — see
        `GmbLocationRepository.list_enabled_for_reply_automation` — this
        query only narrows by the review's OWN state), not past its
        Content-retention window, with no CURRENT attempt that is
        OWNER-owned (automation must never touch a review the owner has
        already started working on) — and:

          - 4 or 5 stars (never `>=`, never a legacy rating-range setting
            — see `GmbReplyGenerationService.automate_review`'s own
            docstring): eligible unless the current attempt is already
            `PUBLISHED` (done) or `CONFLICT` (requires the owner's own
            explicit edit + re-approve) — a prior `GENERATED`/`APPROVED`/
            `PUBLISH_FAILED` automation attempt is safe to retry with a
            fresh one. Auto-PUBLISHED once eligible — see
            `GmbReplyGenerationService._generate_validate_approve_publish_automated`.
          - 1, 2 or 3 stars (GMB-9F FIX-1): eligible unless a current
            AUTOMATION attempt already SUCCEEDED — that already IS the
            owner-facing suggestion (this path never reaches PUBLISHED/
            CONFLICT at all, so those two states are not meaningful
            "done" markers here); only a FAILED attempt (nothing was ever
            produced) is retried. Generates a suggestion ONLY — never
            approved, never published — see
            `GmbReplyGenerationService._generate_suggestion_automated`.

        GMB-9K: also excludes any review whose SYNCED `google_reply_comment`
        is already non-`NULL` — Google already has a reply, from before this
        review was ever selected as an automation candidate, so automation
        must not touch it at all (no generation, no attempt row, no
        attempt-cap consumption — see `GmbReplyGenerationService
        ._automation_pre_generation_check`'s own GMB-9K docstring for the
        full "why a DB-synced check here is necessarily a snapshot, not the
        final word" reasoning, and why the live pre-publish Google read
        remains the separate, still-necessary safety net for a reply that
        appears AFTER this scan). This is intentionally a plain `IS NULL`
        column check — no join, no subquery, no per-review Google call —
        so this exclusion costs nothing beyond what the query already scans.

        Attempt cap (`max_automation_attempts`, the worker passes
        `gmb_reply_automation_max_attempts_per_review`): a review that
        already has that many AUTOMATION attempts would only be rejected by
        the service's own cap check (`RateLimitException` ->
        `MAX_ATTEMPTS_EXCEEDED`) after being selected, locked and processed —
        and, since nothing about it ever changes, selected again on the very
        next pass (a hot loop). So it is excluded here, before any work.
        `None` (the default) keeps the old, uncapped behaviour for any other
        caller.

        Review-resource 404 holds (`GmbReviewNotFoundHold`): an attempt held
        because Google 404'd the review's `get`/`updateReply` is NEVER a
        candidate for a NEW attempt (that would regenerate the AI reply for
        an already-approved one). The exception is a hold that is still on
        its recovery ladder (every value except `PERSISTENT`) on a 4-5★
        AUTOMATION attempt whose review a LATER successful sync has returned
        (`last_synced_at` after the failed publish — the "recovery is due"
        signal, so recovery runs are spaced by the sync cadence): that one
        is selected so the service can re-run the publish of the SAME
        approved attempt. It creates no attempt, so the cap does not apply,
        and — unlike new work — it is selected even when a sync has recorded
        a Google reply (see the `google_reply_comment` comment below). A
        `PERSISTENT` hold is never selected again.

        This is a cheap SCAN-TIME pre-filter, not the sole authority —
        `GmbReplyGenerationService.automate_review` re-verifies every one
        of these conditions again itself, both before generating and
        again immediately before the Google write (4-5★ path only), against
        a fresh read (see that method's own docstring for why a scan-time
        snapshot can never be fully trusted by the time processing
        actually happens).
        """
        not_review_404_held = or_(
            GmbReplyGenerationAttempt.hold_reason.is_(None),
            GmbReplyGenerationAttempt.hold_reason.not_in(list(REVIEW_404_HOLDS)),
        )
        auto_publish_retryable = (
            GmbReview.star_rating.in_((4, 5))
            & or_(
                # NULL `workflow_status` (a FAILED attempt with no draft —
                # only a SUCCEEDED one ever gets a workflow_status, see
                # that column's own docstring) must count as "not
                # terminal" too: plain SQL `NOT IN` against a NULL column
                # evaluates to NULL (excluded), not TRUE, so this is
                # spelled out explicitly rather than relying on
                # `.not_in(...)` alone.
                GmbReplyGenerationAttempt.workflow_status.is_(None),
                GmbReplyGenerationAttempt.workflow_status.not_in(
                    [GmbReplyWorkflowStatus.PUBLISHED.value, GmbReplyWorkflowStatus.CONFLICT.value]
                ),
            )
        )
        suggestion_retryable = GmbReview.star_rating.in_((1, 2, 3)) & (
            GmbReplyGenerationAttempt.status == GmbReplyGenerationStatus.FAILED
        )
        # Review-404 recovery: same-attempt re-publish after a later sync
        # returned the review — see the docstring above.
        review_404_recoverable = (
            (GmbReplyGenerationAttempt.origin == GmbReplyOrigin.AUTOMATION.value)
            & GmbReview.star_rating.in_((4, 5))
            & GmbReplyGenerationAttempt.hold_reason.in_(list(REVIEW_404_RECOVERABLE_HOLDS))
            & GmbReplyGenerationAttempt.workflow_status.in_(
                [GmbReplyWorkflowStatus.PUBLISH_FAILED.value, GmbReplyWorkflowStatus.APPROVED.value]
            )
            & (GmbReplyGenerationAttempt.approved_by == GmbReplyApprovedBy.AUTOMATION_RULE.value)
            & GmbReplyGenerationAttempt.approved_text.is_not(None)
            & GmbReplyGenerationAttempt.publish_attempted_at.is_not(None)
            & (GmbReview.last_synced_at > GmbReplyGenerationAttempt.publish_attempted_at)
        )
        new_attempt_candidate = or_(
            GmbReplyGenerationAttempt.id.is_(None),
            (
                (GmbReplyGenerationAttempt.origin == GmbReplyOrigin.AUTOMATION.value)
                & not_review_404_held
                & (auto_publish_retryable | suggestion_retryable)
            ),
        )
        if max_automation_attempts is not None:
            earlier_attempts = aliased(GmbReplyGenerationAttempt)
            automation_attempt_count = (
                select(func.count())
                .select_from(earlier_attempts)
                .where(
                    earlier_attempts.gmb_review_id == GmbReview.id,
                    earlier_attempts.origin == GmbReplyOrigin.AUTOMATION.value,
                )
                .correlate(GmbReview)
                .scalar_subquery()
            )
            new_attempt_candidate = new_attempt_candidate & (automation_attempt_count < max_automation_attempts)
        stmt = (
            select(GmbReview)
            .outerjoin(
                GmbReplyGenerationAttempt,
                (GmbReplyGenerationAttempt.gmb_review_id == GmbReview.id)
                & GmbReplyGenerationAttempt.is_current.is_(True),
            )
            .where(
                GmbReview.gmb_location_id == gmb_location_id,
                GmbReview.star_rating.in_((1, 2, 3, 4, 5)),
                GmbReview.content_retention_expires_at > now,
                # GMB-9K: Google already has a reply — never a candidate,
                # regardless of rating band or any current-attempt state.
                # GMB-9K applies to NEW work only: a review-404 recovery must still be
                # selectable when a sync has since recorded a reply on Google — it
                # may be Sendlo's own reply that landed despite the 404, which the
                # recovery run's fresh GET reconciles (exact match -> PUBLISHED,
                # a different reply -> the existing conflict); never a new write.
                or_(
                    and_(GmbReview.google_reply_comment.is_(None), new_attempt_candidate),
                    review_404_recoverable,
                ),
            )
            .order_by(GmbReview.google_create_time.asc())
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def get_owned_by_user(
        self, *, review_id: uuid.UUID, user_id: uuid.UUID, now: datetime | None = None
    ) -> GmbReview | None:
        """`now` (GMB-9A) is opt-in, same convention as
        `GmbLocationRepository.get_owned_by_user`: when given, a review whose
        Content-retention window has already passed is treated as absent even
        if the retention sweep has not physically deleted its row yet — so an
        expired review's Content (including its media) is never served in the
        gap between expiry and the sweep. Callers that omit it keep the
        previous behavior exactly.
        """
        stmt = (
            select(GmbReview)
            .join(GmbLocation, GmbLocation.id == GmbReview.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbReview.id == review_id, GmbAccount.user_id == user_id)
        )
        if now is not None:
            stmt = stmt.where(GmbReview.content_retention_expires_at > now)
        return await self._session.scalar(stmt)

    async def list_for_location(
        self, *, gmb_location_id: uuid.UUID, offset: int, limit: int, now: datetime | None = None
    ) -> tuple[list[GmbReview], int]:
        """`now` (GMB-9A): opt-in exclusion of reviews already past their
        Content-retention window — applied to both the page and the total, so
        pagination stays consistent. See `get_owned_by_user`."""
        filters = [GmbReview.gmb_location_id == gmb_location_id]
        if now is not None:
            filters.append(GmbReview.content_retention_expires_at > now)
        total = int(
            await self._session.scalar(select(func.count()).select_from(GmbReview).where(*filters)) or 0
        )
        stmt = (
            select(GmbReview)
            .where(*filters)
            .order_by(GmbReview.google_update_time.desc())
            .offset(offset)
            .limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def delete_expired_reviews(self, *, now: datetime, limit: int = 500) -> int:
        """Deletes every row past its `content_retention_expires_at` —
        the WHOLE row, not individual fields. Google's Business Profile
        API content policy defines "Content" as any data provided through
        the API with no stated exemption for identifiers, ratings, or
        status fields (see `GmbReview`'s module docstring); since nearly
        every column here is Google-provided, a partial field-null would
        leave Content in place under a different name. Called once per
        review-sync-worker pass — cheap, indexed query; `limit` caps how
        many rows one pass touches so a large backlog (e.g. after the
        worker was down for a while) doesn't turn into one giant
        transaction.

        Consequence: a review deleted this way is indistinguishable from
        one never synced at all. If Google still returns it on a later
        sync, `upsert_from_google` correctly (if perhaps surprisingly)
        reports it as `is_new=True` again — see the module docstring's
        Phase 5/6 note.
        """
        ids_stmt = (
            select(GmbReview.id)
            .where(GmbReview.content_retention_expires_at <= now)
            .limit(limit)
        )
        expired_ids = list(await self._session.scalars(ids_stmt))
        if not expired_ids:
            return 0
        await self._session.execute(delete(GmbReview).where(GmbReview.id.in_(expired_ids)))
        await self._session.flush()
        return len(expired_ids)
