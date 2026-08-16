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

    async def list_all(self) -> list[Plan]:
        """Admin-scoped — includes inactive plans, unlike `list_active`
        (used only by `app/api/v1/internal_plan.py`, so an admin can see and
        re-enable a disabled plan)."""
        stmt = select(Plan).order_by(Plan.amount)
        return list(await self._session.scalars(stmt))

    async def create(self, plan: Plan) -> Plan:
        self._session.add(plan)
        await self._session.flush()
        return plan

    async def delete(self, plan: Plan) -> None:
        """Hard delete — only ever called after `AdminPlanService.delete_plan`
        has confirmed zero subscriptions (any status) reference this plan."""
        await self._session.delete(plan)
        await self._session.flush()

    async def save(self, plan: Plan) -> None:
        """Persists in-place mutations (e.g. a lazily-cached `provider_plan_id`,
        or an admin edit via `AdminPlanService`)."""
        await self._session.flush()
        # `updated_at`'s `onupdate=func.now()` is DB-computed, not known
        # client-side — after an UPDATE flush, SQLAlchemy marks it expired
        # pending a re-SELECT. If the caller immediately serializes this
        # object in the same request (e.g. `internal_plan.py`'s `PATCH`
        # returning `InternalPlanResponse`), a synchronous Pydantic
        # attribute access can't perform that lazy async re-SELECT itself
        # and raises `MissingGreenlet`. Refreshing here, inside an active
        # `await`, avoids ever hitting that path downstream — same fix
        # already applied to `SubscriptionRepository.save`.
        await self._session.refresh(plan)
