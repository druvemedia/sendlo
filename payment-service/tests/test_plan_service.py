import uuid

import pytest

from app.core.config import Settings
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
from app.services.exceptions import PlanNotFound
from app.services.plan_service import PlanService

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s")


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


# ----------------------------------------------------------------------
# Payment Service 2.0.1 — list_catalog (GET /plans composition)
# ----------------------------------------------------------------------


async def test_list_catalog_always_includes_synthesized_free_and_enterprise(db_session):
    service = PlanService(plan_repo=PlanRepository(db_session))

    result = await service.list_catalog(settings=_settings())

    slugs = {p.slug for p in result.plans}
    assert "free" in slugs
    assert "enterprise" in slugs
    free_entry = next(p for p in result.plans if p.slug == "free")
    enterprise_entry = next(p for p in result.plans if p.slug == "enterprise")
    # Neither is a real, checkoutable row.
    assert free_entry.id is None
    assert free_entry.amount is None
    assert enterprise_entry.id is None
    assert enterprise_entry.amount is None
    assert enterprise_entry.customizable is True
    assert enterprise_entry.display["cta"] == "CONTACT_SALES"


async def test_list_catalog_free_entry_uses_settings_free_tier_defaults(db_session):
    service = PlanService(plan_repo=PlanRepository(db_session))
    settings = _settings()

    result = await service.list_catalog(settings=settings)

    free_entry = next(p for p in result.plans if p.slug == "free")
    assert free_entry.limits == settings.free_tier_limits
    assert free_entry.features == settings.free_tier_features


async def test_list_catalog_includes_real_active_plans_by_default(db_session):
    repo = PlanRepository(db_session)
    plan = await repo.create(
        Plan(slug=f"cat-{uuid.uuid4().hex[:8]}", name="Catalog Plan", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=True)
    )
    service = PlanService(plan_repo=repo)

    result = await service.list_catalog(settings=_settings())

    entry = next(p for p in result.plans if p.slug == plan.slug)
    assert entry.id == plan.id
    assert entry.amount == plan.amount


async def test_list_catalog_excludes_show_in_pricing_false(db_session):
    repo = PlanRepository(db_session)
    hidden = await repo.create(
        Plan(slug=f"hid-{uuid.uuid4().hex[:8]}", name="Hidden", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=True, display={"show_in_pricing": False})
    )
    service = PlanService(plan_repo=repo)

    result = await service.list_catalog(settings=_settings())

    assert hidden.slug not in {p.slug for p in result.plans}


async def test_list_catalog_orders_real_plans_by_sort_order(db_session):
    repo = PlanRepository(db_session)
    marker = uuid.uuid4().hex[:6]
    second = await repo.create(
        Plan(slug=f"ord-b-{marker}", name="B", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=True, display={"sort_order": 2})
    )
    first = await repo.create(
        Plan(slug=f"ord-a-{marker}", name="A", amount=100, currency="INR",
             billing_interval=BillingInterval.ONE_TIME, active=True, display={"sort_order": 1})
    )
    service = PlanService(plan_repo=repo)

    result = await service.list_catalog(settings=_settings())

    slugs_in_order = [p.slug for p in result.plans if p.slug in {first.slug, second.slug}]
    assert slugs_in_order == [first.slug, second.slug]


async def test_list_catalog_feature_catalog_has_stable_keys(db_session):
    service = PlanService(plan_repo=PlanRepository(db_session))

    result = await service.list_catalog(settings=_settings())

    keys = {f.key for f in result.features}
    assert keys == {
        "public_reply", "interactive_buttons", "hide_comment", "workflow_builder",
        "wait_step", "media_specific_automation", "watermark", "priority_support",
    }
    assert all(f.label for f in result.features)
