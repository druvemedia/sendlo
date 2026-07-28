"""Integration tests for `PlanRepository`."""

import uuid

import pytest

from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository

pytestmark = pytest.mark.asyncio


def _plan(**overrides) -> Plan:
    defaults = dict(
        slug=f"plan-{uuid.uuid4().hex[:12]}",
        name="Test Plan",
        amount=10000,
        currency="INR",
        billing_interval=BillingInterval.ONE_TIME,
        trial_days=0,
    )
    defaults.update(overrides)
    return Plan(**defaults)


async def test_create_and_get_by_id(db_session):
    repo = PlanRepository(db_session)
    plan = await repo.create(_plan())

    fetched = await repo.get_by_id(plan.id)
    assert fetched is not None
    assert fetched.slug == plan.slug


async def test_get_by_slug(db_session):
    repo = PlanRepository(db_session)
    plan = await repo.create(_plan(slug="unique-slug-abc"))

    fetched = await repo.get_by_slug("unique-slug-abc")
    assert fetched is not None
    assert fetched.id == plan.id


async def test_list_active_excludes_inactive(db_session):
    repo = PlanRepository(db_session)
    active = await repo.create(_plan(active=True))
    inactive = await repo.create(_plan(active=False))

    slugs = {p.slug for p in await repo.list_active()}
    assert active.slug in slugs
    assert inactive.slug not in slugs


async def test_save_persists_provider_plan_id_mutation(db_session):
    """This is exactly the lazy-cache write path `SubscriptionService`
    relies on (`_get_or_create_provider_plan`)."""
    repo = PlanRepository(db_session)
    plan = await repo.create(_plan(billing_interval=BillingInterval.MONTHLY))

    plan.provider_plan_id = "plan_xxx"
    await repo.save(plan)

    fetched = await repo.get_by_id(plan.id)
    assert fetched.provider_plan_id == "plan_xxx"
