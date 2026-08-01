"""`app/scripts/seed_plans.py` — idempotent upsert-by-slug (plan deviation #11)."""

import pytest
import pytest_asyncio

from app.db.session import database
from app.models.enums import BillingInterval
from app.repositories.plan_repository import PlanRepository
from app.scripts.seed_plans import _PLANS, seed_plans

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _dispose_after():
    yield
    await database.dispose()


async def test_seed_plans_is_idempotent_and_creates_expected_slugs():
    await seed_plans()
    await seed_plans()  # second run must not duplicate anything

    async with database.session_scope() as session:
        repo = PlanRepository(session)
        for spec in _PLANS:
            plan = await repo.get_by_slug(spec["slug"])
            assert plan is not None
            assert plan.amount == spec["amount"]
            assert plan.billing_interval == spec["billing_interval"]
            assert plan.limits == spec["limits"]
            assert plan.features == spec["features"]


async def test_seed_plans_updates_amount_on_re_run(monkeypatch):
    await seed_plans()

    async with database.session_scope() as session:
        original = await PlanRepository(session).get_by_slug("test-1rs")
        original_id = original.id

    monkeypatch.setitem(_PLANS[0], "amount", 200)
    await seed_plans()

    async with database.session_scope() as session:
        updated = await PlanRepository(session).get_by_slug("test-1rs")
        assert updated.id == original_id  # same row, not a duplicate
        assert updated.amount == 200

    monkeypatch.setitem(_PLANS[0], "amount", 100)  # restore for other tests/live use
    await seed_plans()
