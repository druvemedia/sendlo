"""`BillingService` — service-layer coverage for `GET /billing/status` and
`GET /plans/current`'s underlying logic."""

import uuid

import pytest

from app.core.config import Settings
from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.billing_service import BillingService

pytestmark = pytest.mark.asyncio


def _make_service(db_session) -> BillingService:
    return BillingService(subscription_repo=SubscriptionRepository(db_session), plan_repo=PlanRepository(db_session))


async def test_get_status_free_tier_has_no_plan(db_session):
    service = _make_service(db_session)

    result = await service.get_status(user_id=uuid.uuid4())

    assert result.subscription_status == "NONE"
    assert result.plan is None
    assert result.payment_pending is False


async def test_get_status_pending_manual_subscription_is_payment_pending(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(
            slug=f"p-{uuid.uuid4().hex[:12]}", name="Gold", amount=29900, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
        )
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_service(db_session)

    result = await service.get_status(user_id=subscription.user_id)

    assert result.payment_pending is True
    assert result.renewal_mode == "MANUAL"
    assert result.plan.name == "Gold"


async def test_get_current_plan_free_tier_uses_settings_defaults(db_session):
    service = _make_service(db_session)
    settings = Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s")

    result = await service.get_current_plan(user_id=uuid.uuid4(), settings=settings)

    # Super Admin Control Plane project (Free Plan §6c): `plan` is now the
    # canonical Free `Plan` row (seeded verbatim from these same settings
    # constants — see alembic/versions/f1a9d3c7e264_free_plan_row.py), not
    # a bare "Free" string. `limits` is unchanged; `features` carries one
    # deliberate delta — see test_billing_api.py's identical case for why.
    assert result.plan.slug == "free"
    assert result.plan.name == "Free"
    assert result.limits == settings.free_tier_limits
    expected_features = {
        **settings.free_tier_features,
        "workflow": {**settings.free_tier_features["workflow"], "follow_gate": False},
    }
    assert result.features == expected_features


async def test_get_current_plan_for_subscribed_user(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(
            slug=f"p-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
            billing_interval=BillingInterval.MONTHLY, limits={"automations": 50}, features={"priority_support": True},
        )
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)

    result = await service.get_current_plan(user_id=subscription.user_id, settings=Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s"))

    assert result.plan.name == "Pro"
    assert result.limits == {"automations": 50}
    assert result.features == {"priority_support": True}
