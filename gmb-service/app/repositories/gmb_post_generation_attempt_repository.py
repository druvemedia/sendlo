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
