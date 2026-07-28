import uuid

import pytest

from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from app.services.exceptions import PlanNotFound
from app.services.plan_service import PlanService

pytestmark = pytest.mark.asyncio


async def test_list_active_plans_excludes_inactive(db_session):
    repo = PlanRepository(db_session)
    active = await repo.create(
        Plan(slug=f"a-{uuid.uuid4().hex[:8]}", name="Active", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=True)
    )
    inactive = await repo.create(
        Plan(slug=f"i-{uuid.uuid4().hex[:8]}", name="Inactive", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=False)
    )
    service = PlanService(plan_repo=repo)
    plans = await service.list_active_plans()
    plan_ids = {p.id for p in plans}

    # Other tests/scripts commit real plan rows against this same live DB
    # (checkout/subscription/API/E2E/seed_plans tests) — don't assume this
    # is the only active plan in the table, just that ours behaves correctly.
    assert active.id in plan_ids
    assert inactive.id not in plan_ids


async def test_get_plan_raises_not_found_for_inactive(db_session):
    repo = PlanRepository(db_session)
    plan = await repo.create(
        Plan(slug=f"i-{uuid.uuid4().hex[:8]}", name="Inactive", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=False)
    )
    service = PlanService(plan_repo=repo)

    with pytest.raises(PlanNotFound):
        await service.get_plan(plan.id)


async def test_get_plan_raises_not_found_for_unknown_id(db_session):
    service = PlanService(plan_repo=PlanRepository(db_session))
    with pytest.raises(PlanNotFound):
        await service.get_plan(uuid.uuid4())
