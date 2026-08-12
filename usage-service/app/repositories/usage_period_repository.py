"""Persistence for `UsagePeriod`. Pure CRUD — period-rollover business
rules (when to create a new one, upgrade/downgrade carry-over) are Phase
8's job, not this scaffold's."""

import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.usage_period import UsagePeriod


class UsagePeriodRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, period_id: uuid.UUID) -> UsagePeriod | None:
        return await self._session.get(UsagePeriod, period_id)

    async def get_current_for_user(self, user_id: uuid.UUID) -> UsagePeriod | None:
        stmt = select(UsagePeriod).where(UsagePeriod.user_id == user_id, UsagePeriod.is_current.is_(True))
        return await self._session.scalar(stmt)

    async def create(self, period: UsagePeriod) -> UsagePeriod:
        self._session.add(period)
        await self._session.flush()
        await self._session.refresh(period)
        return period

    async def mark_superseded(self, user_id: uuid.UUID) -> None:
        """Flips any existing current period for `user_id` to
        `is_current=False` — called immediately before creating the new
        current period, so the partial-unique-index on `is_current=True`
        never sees two rows for the same user at once."""
        await self._session.execute(
            update(UsagePeriod).where(UsagePeriod.user_id == user_id, UsagePeriod.is_current.is_(True)).values(is_current=False)
        )
        await self._session.flush()
