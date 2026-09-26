"""Persistence for `GmbPostGenerationAttempt` (AI-COMMON-4, extended by
GMB-6 for owner editing/approval/publishing). Generation orchestration,
prompts, and validation all live in `GmbPostGenerationService`/
`app/services/ai/` — this repo only reads/writes rows. Unlike
`GmbReplyGenerationAttemptRepository`, there is no `is_current`/
`set_current` concept — every row is an independent draft (see the
model's module docstring).
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbPostGenerationStatus
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt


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
        self, *, gmb_location_id: uuid.UUID, offset: int, limit: int
    ) -> tuple[list[GmbPostGenerationAttempt], int]:
        filters = [GmbPostGenerationAttempt.gmb_location_id == gmb_location_id]
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(GmbPostGenerationAttempt).where(*filters)
            )
            or 0
        )
        stmt = (
            select(GmbPostGenerationAttempt)
            .where(*filters)
            .order_by(GmbPostGenerationAttempt.created_at.desc())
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
