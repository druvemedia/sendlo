"""Read-only access to `plans`. No create/update surface — none of the
milestone's 10 API routes author plans; rows are seeded via
`app/scripts/seed_plans.py` (see plan deviation #11)."""

import uuid

from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from app.services.exceptions import PlanNotFound


class PlanService:
    def __init__(self, *, plan_repo: PlanRepository) -> None:
        self._plans = plan_repo

    async def list_active_plans(self) -> list[Plan]:
        return await self._plans.list_active()

    async def get_plan(self, plan_id: uuid.UUID) -> Plan:
        plan = await self._plans.get_by_id(plan_id)
        if plan is None or not plan.active:
            raise PlanNotFound()
        return plan
