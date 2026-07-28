"""Persistence for `Plan`. Pure CRUD — no pricing/business logic (that's
`PlanService`'s job)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plan import Plan


class PlanRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, plan_id: uuid.UUID) -> Plan | None:
        return await self._session.get(Plan, plan_id)

    async def get_by_slug(self, slug: str) -> Plan | None:
        stmt = select(Plan).where(Plan.slug == slug)
        return await self._session.scalar(stmt)

    async def list_active(self) -> list[Plan]:
        stmt = select(Plan).where(Plan.active.is_(True)).order_by(Plan.amount)
        return list(await self._session.scalars(stmt))

    async def create(self, plan: Plan) -> Plan:
        self._session.add(plan)
        await self._session.flush()
        return plan

    async def save(self, plan: Plan) -> None:
        """Persists in-place mutations (e.g. a lazily-cached `provider_plan_id`)."""
        await self._session.flush()
