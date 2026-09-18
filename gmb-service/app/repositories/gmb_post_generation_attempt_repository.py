"""Persistence for `GmbPostGenerationAttempt` (AI-COMMON-4). Generation
orchestration, prompts, and validation all live in
`GmbPostGenerationService`/`app/services/ai/` — this repo only reads/writes
rows. Unlike `GmbReplyGenerationAttemptRepository`, there is no
`is_current`/`set_current` concept — every row is an independent draft
(see the model's module docstring).
"""

import uuid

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

    async def get_owned_by_user(
        self, *, post_id: uuid.UUID, user_id: uuid.UUID
    ) -> GmbPostGenerationAttempt | None:
        from app.models.gmb_account import GmbAccount
        from app.models.gmb_location import GmbLocation

        stmt = (
            select(GmbPostGenerationAttempt)
            .join(GmbLocation, GmbLocation.id == GmbPostGenerationAttempt.gmb_location_id)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbPostGenerationAttempt.id == post_id, GmbAccount.user_id == user_id)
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
