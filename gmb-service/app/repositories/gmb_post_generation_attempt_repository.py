"""Persistence for `GmbPostGenerationAttempt` (AI-COMMON-4, extended by
GMB-6 for owner editing/approval/publishing). Generation orchestration,
prompts, and validation all live in `GmbPostGenerationService`/
`app/services/ai/` — this repo only reads/writes rows. Unlike
`GmbReplyGenerationAttemptRepository`, there is no `is_current`/
`set_current` concept — every row is an independent draft (see the
model's module docstring).
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import (
    GmbPostGenerationStatus,
    GmbPostGoogleAction,
    GmbPostGoogleActionOutcome,
    GmbPostSeriesOccurrenceStatus,
    GmbPostWorkflowStatus,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_google_action import GmbPostGoogleActionRecord
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.services.post_topic_selection import TOPIC_KIND_MANUAL

# --- POST-MGMT-1: the owner-facing post list views -------------------------
# The single definition of which workflow states each list view contains.
# `None` = every usable post. A post is in exactly one of the non-"all" views:
# "pending" is APPROVED (approved, waiting for / scheduled to publish — never
# shown as published). "published" is publication HISTORY, not a workflow state
# (POST-MGMT-3, see `published_history_predicate`): it may also hold a post whose
# editable state moved on (e.g. EDITED after the owner edited a live post), so it
# is the one view that can overlap another.
_W = GmbPostWorkflowStatus
POST_LIST_VIEWS: dict[str, tuple[str, ...] | None] = {
    # "all" = every usable post except the ones the owner discarded.
    "all": None,
    "drafts": (_W.GENERATED.value, _W.EDITED.value),
    "pending": (_W.APPROVED.value,),
    "published": None,  # publication history — `published_history_predicate`
    "attention": (_W.PUBLISH_FAILED.value, _W.PUBLISH_UNKNOWN.value),
    "removed": (_W.UNPUBLISHED.value,),
    "discarded": (_W.DISCARDED.value,),
}
_PUBLISHED_ORDER_VIEWS = frozenset({"published", "removed"})


def usable_post_predicate():
    """A row the owner can act on: the AI generation SUCCEEDED and its current
    text (the owner's edit, else the generated body) is not blank. FAILED
    attempts — the "empty drafts" — have no text and are excluded; they stay
    stored with their error details. Image progress never affects this."""
    model = GmbPostGenerationAttempt
    effective_body = func.coalesce(model.edited_body, model.body, "")
    return and_(
        model.status == GmbPostGenerationStatus.SUCCEEDED,
        func.length(func.btrim(effective_body)) > 0,
    )

# GMB-11D: a series draft the owner never took past editing, whose slot was then
# skipped/cancelled/expired, was abandoned — it is not part of the location's
# content stream. Anything the owner approved (or that reached Google) always is.
_ABANDONED_OCCURRENCE_STATUSES = (
    GmbPostSeriesOccurrenceStatus.SKIPPED.value,
    GmbPostSeriesOccurrenceStatus.CANCELLED.value,
    GmbPostSeriesOccurrenceStatus.EXPIRED.value,
)
_UNAPPROVED_WORKFLOW_STATUSES = (GmbPostWorkflowStatus.GENERATED.value, GmbPostWorkflowStatus.EDITED.value)
_TEMPLATE_PROVIDER = "template"


def published_history_predicate():
    """POST-MGMT-3: the post has a Google-confirmed publication that was not
    later removed from Google. `published_at` is only ever set from a confirmed
    publication (`_mark_published`, or a verification that found the post on
    Google) and is never cleared — an owner edit keeps it — so it is the
    publication record; nothing here infers or fabricates one. A removal is the
    append-only `gmb_post_google_actions` GOOGLE_DELETE/SUCCEEDED row recorded at
    or after that publication (needed because an edit clears `google_deleted_at`);
    a later re-publication (newer `published_at`) counts again. UNPUBLISHED and
    DISCARDED rows are never history (discard refuses any published post)."""
    model, action = GmbPostGenerationAttempt, GmbPostGoogleActionRecord
    removed_after_publication = exists().where(
        action.post_id == model.id,
        action.action == GmbPostGoogleAction.GOOGLE_DELETE.value,
        action.outcome == GmbPostGoogleActionOutcome.SUCCEEDED.value,
        action.created_at >= model.published_at,
    )
    return and_(
        model.published_at.is_not(None),
        model.workflow_status.not_in((_W.UNPUBLISHED.value, _W.DISCARDED.value)),
        ~removed_after_publication,
    )


class GmbPostGenerationAttemptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, **kwargs) -> GmbPostGenerationAttempt:
        row = GmbPostGenerationAttempt(**kwargs)
        self._session.add(row)
        await self._session.flush()
        return row

    async def save(self, row: GmbPostGenerationAttempt) -> None:
        """GMB-6: flushes in-place mutations to an already-loaded row
        (owner edit/approve/publish) — same minimal shape as
        `GmbReplyGenerationAttemptRepository.save`."""
        await self._session.flush()

    async def get_owned_by_user(
        self, *, post_id: uuid.UUID, user_id: uuid.UUID, now: datetime | None = None
    ) -> GmbPostGenerationAttempt | None:
        from app.models.gmb_account import GmbAccount
        from app.models.gmb_location import GmbLocation

        stmt = (
            select(GmbPostGenerationAttempt)
            .join(GmbLocation, GmbLocation.id == GmbPostGenerationAttempt.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbPostGenerationAttempt.id == post_id, GmbAccount.user_id == user_id)
        )
        row = await self._session.scalar(stmt)
        if row is not None and now is not None:
            await self._apply_content_expiry(row, now=now)
        return row

    async def get_by_id(self, post_id: uuid.UUID) -> GmbPostGenerationAttempt | None:
        """GMB-10F: worker-side read by id (no owner scoping — the schedule
        row already names the post), always refreshed from the database."""
        stmt = (
            select(GmbPostGenerationAttempt)
            .where(GmbPostGenerationAttempt.id == post_id)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def lock_for_update(self, post_id: uuid.UUID) -> GmbPostGenerationAttempt | None:
        """GMB-10F: `SELECT ... FOR UPDATE` on the post row, refreshing the
        in-memory copy (`populate_existing`). Serialises schedule-create /
        edit / publish-now decisions about ONE post at the database level (the
        Redis lock guarding those operations fails open)."""
        stmt = (
            select(GmbPostGenerationAttempt)
            .where(GmbPostGenerationAttempt.id == post_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def list_for_location(
        self, *, gmb_location_id: uuid.UUID, offset: int, limit: int, view: str | None = None
    ) -> tuple[list[GmbPostGenerationAttempt], int]:
        """`view=None` keeps the original contract: every attempt row, newest
        created first. A `view` (POST-MGMT-1, one of `POST_LIST_VIEWS`) lists
        only usable posts — a FAILED generation attempt (no text; kept for
        operations, still readable by id) never appears — filtered to that
        view's workflow states, with Published/Removed ordered by publication."""
        model = GmbPostGenerationAttempt
        filters = [model.gmb_location_id == gmb_location_id]
        order = [model.created_at.desc(), model.id.desc()]
        if view is not None:
            filters.append(usable_post_predicate())
            statuses = POST_LIST_VIEWS[view]
            if view == "published":
                filters.append(published_history_predicate())
            elif statuses is not None:
                filters.append(model.workflow_status.in_(statuses))
            else:
                filters.append(model.workflow_status != _W.DISCARDED.value)
            if view in _PUBLISHED_ORDER_VIEWS:
                order = [model.published_at.desc().nulls_last(), model.created_at.desc(), model.id.desc()]
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(model).where(*filters)
            )
            or 0
        )
        stmt = (
            select(model)
            .where(*filters)
            .order_by(*order)
            .offset(offset)
            .limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    # ------------------------------------------------------------------
    # GMB-10B-2: topic rotation history
    # ------------------------------------------------------------------
    async def get_last_used_at_for_topic_keys(
        self, *, gmb_location_id: uuid.UUID, topic_keys: list[str]
    ) -> dict[str, datetime]:
        """One bounded, location-scoped `DISTINCT ON` query returning the
        most recent `created_at` of a SUCCEEDED attempt for each of
        `topic_keys` — the minimum data GMB-10B-2's least-recently-used
        rotation needs (`post_topic_selection.select_least_recently_used_service`).

        Bounded by `len(topic_keys)` (the location's own current, usually
        small, set of eligible Google services) — NOT by how many posts
        this location has ever generated, so this stays a single cheap
        query regardless of history size. Never one query per candidate
        service, never one per historical post (see the model's own
        `ix_gmb_post_generation_attempts_location_topic_key_created`
        index, built for exactly this filter+order shape).

        Only `SUCCEEDED` attempts count as "used" — a FAILED attempt
        never actually produced a post, so it must not make an otherwise
        never-used service look recently used. A topic key with no
        SUCCEEDED attempt at all is simply absent from the returned dict
        (the caller/`post_topic_selection` treats that as "never used").

        Empty `topic_keys` short-circuits to `{}` with no query — mirrors
        the same no-op-on-empty-input convention `get_categories`/
        `get_current_by_review_ids` already established.
        """
        if not topic_keys:
            return {}
        stmt = (
            select(GmbPostGenerationAttempt.topic_key, GmbPostGenerationAttempt.created_at)
            .distinct(GmbPostGenerationAttempt.topic_key)
            .where(
                GmbPostGenerationAttempt.gmb_location_id == gmb_location_id,
                GmbPostGenerationAttempt.topic_key.in_(topic_keys),
                GmbPostGenerationAttempt.status == GmbPostGenerationStatus.SUCCEEDED,
            )
            .order_by(GmbPostGenerationAttempt.topic_key, GmbPostGenerationAttempt.created_at.desc())
        )
        rows = (await self._session.execute(stmt)).all()
        return {topic_key: created_at for topic_key, created_at in rows}

    # ------------------------------------------------------------------
    # GMB-11D: recent content history (content rotation)
    # ------------------------------------------------------------------
    async def list_recent_content(
        self, *, gmb_location_id: uuid.UUID, limit: int, body_chars: int
    ) -> list[tuple]:
        """The location's most recent posts, newest first, as
        `(post_type, title, body, cta_text, topic_kind, topic_label)` tuples —
        ONE bounded query (served by `ix_gmb_gmb_post_generation_attempts_location_created`),
        never one per row. Content is the post's CURRENT text, by the same rule
        `GmbPostPublishingService.approve` uses: the owner's edited trio once
        `edited_body` is set, else the generated trio. The body is cut to
        `body_chars` in SQL so full bodies are never loaded.

        Included: SUCCEEDED attempts at THIS location only. Excluded: FAILED
        attempts (no post), `template`-provider stub output (dev/CI only, never
        real content), series drafts the owner never approved whose slot
        was skipped/cancelled/expired (abandoned), and POST-MGMT-2 `DISCARDED`
        posts (the owner set them aside; never published — a restored post is
        back in review and counts again). Topic ROTATION
        (`get_last_used_at_for_topic_keys`) still counts a discarded post as a
        use, exactly as it counts an abandoned draft, so the service the owner
        just rejected is not proposed again first. Ordered by database
        `created_at`, ties broken by id — deterministic, never client time.
        """
        a, o = GmbPostGenerationAttempt, GmbPostSeriesOccurrence
        edited = a.edited_body.is_not(None)
        stmt = (
            select(
                a.post_type,
                case((edited, a.edited_title), else_=a.title),
                func.left(case((edited, a.edited_body), else_=a.body), body_chars),
                case((edited, a.edited_cta_text), else_=a.cta_text),
                a.topic_kind,
                a.topic_label,
            )
            .outerjoin(o, o.id == a.series_occurrence_id)
            .where(
                a.gmb_location_id == gmb_location_id,
                a.status == GmbPostGenerationStatus.SUCCEEDED,
                or_(a.provider.is_(None), a.provider != _TEMPLATE_PROVIDER),
                a.workflow_status.is_distinct_from(GmbPostWorkflowStatus.DISCARDED.value),
                # Written as an explicit OR (never NOT(... AND ...)): a post with no
                # occurrence has a NULL `o.status`, which must INCLUDE the post.
                or_(
                    o.id.is_(None),
                    a.workflow_status.not_in(_UNAPPROVED_WORKFLOW_STATUSES),
                    o.status.not_in(_ABANDONED_OCCURRENCE_STATUSES),
                ),
            )
            .order_by(a.created_at.desc(), a.id.desc())
            .limit(limit)
        )
        return [tuple(row) for row in (await self._session.execute(stmt)).all()]

    # ------------------------------------------------------------------
    # GMB-10D: generated-thumbnail lifecycle
    # ------------------------------------------------------------------
    async def list_expired_images(
        self, *, cutoff: datetime, limit: int
    ) -> list[GmbPostGenerationAttempt]:
        """Rows whose stored thumbnail (or an abandoned in-flight upload)
        is older than `cutoff`: `SUCCEEDED` by `image_generated_at`, a stale
        `PENDING` (crash between upload and DB update) by `created_at`. Uses
        the `(image_status, image_generated_at)` index. Bounded by `limit`."""
        age = func.coalesce(GmbPostGenerationAttempt.image_generated_at, GmbPostGenerationAttempt.created_at)
        stmt = (
            select(GmbPostGenerationAttempt)
            .where(
                GmbPostGenerationAttempt.image_status.in_(("SUCCEEDED", "PENDING")),
                age < cutoff,
            )
            .order_by(age)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def mark_image_expired(self, row: GmbPostGenerationAttempt, *, abandoned: bool) -> None:
        """Clears ONLY the image reference/dimensions; the post text, workflow
        state and the provenance of what generated it (provider/model/origin)
        are untouched. An `EXPIRED` image can be regenerated later."""
        row.image_status = "EXPIRED"
        row.image_object_key = None
        row.image_content_type = None
        row.image_width = row.image_height = row.image_size_bytes = None
        row.image_logo_applied = None
        row.image_error_kind = "ABANDONED_PENDING" if abandoned else None
        await self._session.flush()

    # ------------------------------------------------------------------
    # GMB-12G-1: manual topics the model already judged unrelated
    # ------------------------------------------------------------------
    async def list_recent_unrelated_topic_labels(
        self, *, gmb_location_id: uuid.UUID, within_days: int, limit: int = 50
    ) -> list[str]:
        """The `topic_label`s of this location's MANUAL attempts rejected as
        `unrelated_topic` within the last `within_days` days (database clock),
        newest first, bounded. ONE query on the `(gmb_location_id, created_at)`
        index; the caller compares normalised topic identities."""
        a = GmbPostGenerationAttempt
        stmt = (
            select(a.topic_label)
            .where(
                a.gmb_location_id == gmb_location_id,
                a.created_at >= func.now() - timedelta(days=within_days),
                a.status == GmbPostGenerationStatus.FAILED,
                a.rejection_reason == "unrelated_topic",
                a.topic_kind == TOPIC_KIND_MANUAL,
                a.topic_label.is_not(None),
            )
            .order_by(a.created_at.desc())
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    # ------------------------------------------------------------------
    # GMB-12C: asynchronous image jobs (queue = PENDING rows, claim = CAS)
    # ------------------------------------------------------------------
    @staticmethod
    def _image_job_open(stale_before: datetime):
        """PENDING and either queued (never started) or started by a run that is
        now stale (a dead worker)."""
        a = GmbPostGenerationAttempt
        return and_(
            a.image_status == "PENDING",
            or_(a.image_started_at.is_(None), a.image_started_at < stale_before),
        )

    async def list_image_jobs(
        self, *, stale_before: datetime, created_after: datetime, max_attempts: int, limit: int,
        exclude_location_ids: set[uuid.UUID] | None = None,
    ) -> list[uuid.UUID]:
        """Runnable image jobs, oldest first, bounded."""
        a = GmbPostGenerationAttempt
        stmt = (
            select(a.id)
            .where(
                self._image_job_open(stale_before),
                a.image_attempt_count < max_attempts,
                a.created_at >= created_after,
            )
            .order_by(a.created_at, a.id)
            .limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(a.gmb_location_id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def claim_image_job(
        self, *, attempt_id: uuid.UUID, now: datetime, stale_before: datetime, created_after: datetime,
        max_attempts: int,
    ) -> bool:
        """Compare-and-swap: start ONE run of this job. `now` becomes the run's
        claim token (`image_started_at`). Exactly one concurrent claimer wins;
        a SUCCEEDED/FAILED/SKIPPED row, a live run or an exhausted job is never
        claimed. Clears the previous run's outcome fields."""
        a = GmbPostGenerationAttempt
        stmt = (
            update(a)
            .where(
                a.id == attempt_id,
                self._image_job_open(stale_before),
                a.image_attempt_count < max_attempts,
                a.created_at >= created_after,
            )
            .values(
                image_started_at=now,
                image_attempt_count=a.image_attempt_count + 1,
                image_error_kind=None,
                image_rejection_reason=None,
                image_latency_ms=None,
                image_provider_attempts=None,
                image_provider=None,
                image_model=None,
            )
            .returning(a.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none() is not None

    async def fail_exhausted_image_jobs(
        self, *, stale_before: datetime, created_after: datetime, max_attempts: int, limit: int, error_kind: str
    ) -> list[uuid.UUID]:
        """Finalize open jobs that may not run again (all runs used, or too old)
        as FAILED. Row locks with SKIP LOCKED: safe under concurrent workers."""
        a = GmbPostGenerationAttempt
        victims = (
            select(a.id)
            .where(
                self._image_job_open(stale_before),
                or_(a.image_attempt_count >= max_attempts, a.created_at < created_after),
            )
            .order_by(a.created_at, a.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        stmt = (
            update(a)
            .where(a.id.in_(victims), a.image_status == "PENDING")
            .values(image_status="FAILED", image_error_kind=error_kind, image_object_key=None)
            .returning(a.id)
            .execution_options(synchronize_session=False)
        )
        return list((await self._session.execute(stmt)).scalars())

    # ------------------------------------------------------------------
    # GMB-6 compliance: `google_post_resource_id` Content retention — see
    # `GmbPostGenerationAttempt`'s own module docstring for the policy
    # analysis (same "no identifier exemption" reasoning already locked
    # for review/location identifiers).
    # ------------------------------------------------------------------
    async def _apply_content_expiry(self, row: GmbPostGenerationAttempt, *, now: datetime) -> bool:
        """Idempotent: a no-op unless `google_post_content_expires_at` is
        set AND has passed. Clears ONLY the Google-returned identifier
        (the one Google-derived field this row stores) — never the
        Sendlo-owned workflow/approved/edited fields, which are not
        Content (see the model's own docstring)."""
        if row.google_post_content_expires_at is None or row.google_post_content_expires_at > now:
            return False
        row.google_post_resource_id = None
        row.google_post_content_expires_at = None
        await self._session.flush()
        return True

    async def clear_expired_content(self, *, now: datetime, limit: int = 500) -> int:
        """Periodic-sweep-shaped counterpart to the opportunistic
        `now=`-on-read clearing above — mirrors
        `GmbLocationRepository.clear_expired_content`'s exact shape. GMB-6
        does not wire this into a new worker (no such worker is part of
        this phase's approved scope); it exists so a future phase can
        reuse it without inventing new persistence logic, and so the
        opportunistic path has test coverage for the actual clearing
        behavior it shares."""
        stmt = (
            select(GmbPostGenerationAttempt)
            .where(
                GmbPostGenerationAttempt.google_post_content_expires_at.is_not(None),
                GmbPostGenerationAttempt.google_post_content_expires_at <= now,
            )
            .limit(limit)
        )
        expired = list(await self._session.scalars(stmt))
        cleared = 0
        for row in expired:
            if await self._apply_content_expiry(row, now=now):
                cleared += 1
        return cleared
