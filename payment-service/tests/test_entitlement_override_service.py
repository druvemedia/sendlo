"""Usage & Limits Tracking, Phase 3: `EntitlementOverrideService` and
`SubscriptionService.admin_assign_plan`. Real Postgres (via `db_session`),
`FakeEventPublisher` for capturing what would be published — this is the
concrete proof of every acceptance criterion from the Phase 3 review:
overrides never touch the underlying Plan, removing one falls back to plan
defaults, effective (not raw) limits are what gets published, `-1`/`0`
pass through unchanged, unknown metric keys are rejected, and existing
subscriptions with no override row behave exactly as before Phase 3.
"""

import uuid

import pytest

from app.core.config import Settings
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.entitlement_override_repository import EntitlementOverrideRepository
from app.repositories.feature_repository import FeatureRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.entitlement_override_service import EntitlementOverrideService
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from app.services.exceptions import SubscriptionAlreadyExists
from sendlo_shared.exceptions import ValidationException
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL, SUBSCRIPTION_TOTAL_COUNT=1200)


def _subscription_service(db_session, *, publisher: FakeEventPublisher) -> SubscriptionService:
    settings = _settings()
    return SubscriptionService(
        plan_repo=PlanRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        razorpay=RazorpayProvider(settings),
        event_publisher=publisher,
        settings=settings,
        entitlement_override_repo=EntitlementOverrideRepository(db_session),
    )


def _override_service(db_session, *, publisher: FakeEventPublisher) -> EntitlementOverrideService:
    return EntitlementOverrideService(
        override_repo=EntitlementOverrideRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        subscription_service=_subscription_service(db_session, publisher=publisher),
        feature_repo=FeatureRepository(db_session),
    )


async def _make_enterprise_like_plan(db_session, *, limits: dict | None = None) -> Plan:
    plan = Plan(
        slug=f"enterprise-test-{uuid.uuid4().hex[:8]}",
        name="Enterprise",
        amount=0,
        currency="INR",
        billing_interval=BillingInterval.YEARLY,
        allow_auto_subscription=False,
        allow_manual_payment=False,
        customizable=True,
        limits=limits or {"accounts": -1, "automations": -1, "monthly_dm": -1},
    )
    return await PlanRepository(db_session).create(plan)


async def _assign(db_session, *, publisher: FakeEventPublisher, plan: Plan, user_id: uuid.UUID | None = None):
    service = _subscription_service(db_session, publisher=publisher)
    return await service.admin_assign_plan(
        user_id=user_id or uuid.uuid4(), plan=plan, admin_user_id="admin-1"
    )


# ---------------------------------------------------------------------
# Manual assignment (Enterprise, without needing a separate plan per
# business — one shared plan row + subscription-level overrides).
# ---------------------------------------------------------------------


async def test_admin_assign_plan_creates_active_manual_subscription(db_session):
    plan = await _make_enterprise_like_plan(db_session)
    publisher = FakeEventPublisher()

    subscription = await _assign(db_session, publisher=publisher, plan=plan)

    assert subscription.plan_id == plan.id
    assert subscription.status.value == "ACTIVE"
    assert subscription.renewal_mode.value == "MANUAL"
    assert subscription.provider_subscription_id is None
    published_names = [e.event_name for e in publisher.published]
    assert published_names == ["subscription.created", "entitlement.changed"]
    assert publisher.published[1].subscription_active is True
    assert publisher.published[1].limits == plan.limits


async def test_admin_assign_plan_rejects_a_user_with_an_existing_subscription(db_session):
    plan = await _make_enterprise_like_plan(db_session)
    publisher = FakeEventPublisher()
    user_id = uuid.uuid4()
    await _assign(db_session, publisher=publisher, plan=plan, user_id=user_id)

    with pytest.raises(SubscriptionAlreadyExists):
        await _assign(db_session, publisher=publisher, plan=plan, user_id=user_id)


# ---------------------------------------------------------------------
# Overrides
# ---------------------------------------------------------------------


async def test_setting_an_override_does_not_modify_the_underlying_plan(db_session):
    plan = await _make_enterprise_like_plan(db_session, limits={"accounts": 10, "monthly_dm": 100000})
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    plan_repo = PlanRepository(db_session)
    service = _override_service(db_session, publisher=publisher)

    await service.set_override(
        user_id=subscription.user_id,
        admin_user_id="admin-1",
        limits_override={"accounts": 500},
        features_override={},
        note="Big customer, more accounts",
    )

    reloaded_plan = await plan_repo.get_by_id(plan.id)
    assert reloaded_plan.limits == {"accounts": 10, "monthly_dm": 100000}  # untouched


async def test_setting_an_override_publishes_effective_not_raw_plan_limits(db_session):
    plan = await _make_enterprise_like_plan(db_session, limits={"accounts": 10, "monthly_dm": 100000})
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    publisher.published.clear()

    await service.set_override(
        user_id=subscription.user_id,
        admin_user_id="admin-1",
        limits_override={"accounts": 500},
        features_override={},
        note=None,
    )

    assert len(publisher.published) == 1
    republished = publisher.published[0]
    assert republished.event_name == "entitlement.changed"
    assert republished.limits == {"accounts": 500, "monthly_dm": 100000}  # merged, override wins


async def test_setting_a_features_override_publishes_effective_deep_merged_features(db_session):
    """Follow Gate / Phase 2, Scenario F equivalent via a subscription-level
    override rather than a plan-wide admin edit: features_override is now a
    real, functional input to the published entitlement, deep-merged (not
    shallow) so a single overridden leaf key doesn't wipe out the plan's
    other feature domains for this one subscription."""
    plan = await _make_enterprise_like_plan(db_session)
    plan.features = {"workflow": {"follow_gate": False, "wait_step": True}, "support": {"priority": False}}
    await PlanRepository(db_session).save(plan)
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    publisher.published.clear()

    await service.set_override(
        user_id=subscription.user_id,
        admin_user_id="admin-1",
        limits_override={},
        features_override={"workflow": {"follow_gate": True}},
        note="Enterprise deal includes Follow Gate",
    )

    assert len(publisher.published) == 1
    republished = publisher.published[0]
    assert republished.event_name == "entitlement.changed"
    assert republished.features == {
        "workflow": {"follow_gate": True, "wait_step": True},  # follow_gate overridden, wait_step untouched
        "support": {"priority": False},  # untouched domain, not wiped out by the deep merge
    }


async def test_removing_a_features_override_falls_back_to_plan_defaults(db_session):
    plan = await _make_enterprise_like_plan(db_session)
    plan.features = {"workflow": {"follow_gate": False}}
    await PlanRepository(db_session).save(plan)
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    await service.set_override(
        user_id=subscription.user_id, admin_user_id="admin-1",
        limits_override={}, features_override={"workflow": {"follow_gate": True}}, note=None,
    )
    publisher.published.clear()

    deleted = await service.delete_override(user_id=subscription.user_id)

    assert deleted is True
    assert len(publisher.published) == 1
    assert publisher.published[0].features == {"workflow": {"follow_gate": False}}  # back to plan default


async def test_removing_an_override_falls_back_to_plan_defaults(db_session):
    plan = await _make_enterprise_like_plan(db_session, limits={"accounts": 10, "monthly_dm": 100000})
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    await service.set_override(
        user_id=subscription.user_id, admin_user_id="admin-1",
        limits_override={"accounts": 500}, features_override={}, note=None,
    )
    publisher.published.clear()

    deleted = await service.delete_override(user_id=subscription.user_id)

    assert deleted is True
    assert await service.get_override(user_id=subscription.user_id) is None
    assert len(publisher.published) == 1
    assert publisher.published[0].limits == {"accounts": 10, "monthly_dm": 100000}  # back to plan defaults


async def test_removing_a_nonexistent_override_is_a_safe_no_op(db_session):
    plan = await _make_enterprise_like_plan(db_session)
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    publisher.published.clear()

    deleted = await service.delete_override(user_id=subscription.user_id)

    assert deleted is False
    assert publisher.published == []  # no spurious republish when nothing changed


async def test_set_override_rejects_unknown_metric_key(db_session):
    plan = await _make_enterprise_like_plan(db_session)
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)

    with pytest.raises(ValidationException):
        await service.set_override(
            user_id=subscription.user_id, admin_user_id="admin-1",
            limits_override={"abc123": 50}, features_override={}, note=None,
        )


async def test_set_override_rejects_follow_gate_nested_under_instagram_instead_of_workflow(db_session):
    """The Follow Gate entitlement investigation's exact production bug,
    reachable via the override path too: `follow_gate` must be set at
    `workflow.follow_gate`, not `instagram.follow_gate` - the latter is
    never read by any consumer."""
    plan = await _make_enterprise_like_plan(db_session)
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)

    with pytest.raises(ValidationException):
        await service.set_override(
            user_id=subscription.user_id, admin_user_id="admin-1",
            limits_override={}, features_override={"instagram": {"follow_gate": True}}, note=None,
        )


async def test_set_override_succeeds_for_a_user_with_no_subscription_at_all(db_session):
    """The L4 fix (docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §8a):
    overrides are user-keyed and plan-independent — a true free-tier user
    (never had a `Subscription` row) must be a valid override target, and
    the republish must still reach a consumer (proven here via the
    `FakeEventPublisher`, standing in for the free-tier propagation gap
    fix in `SubscriptionService.republish_entitlement_for_user`)."""
    publisher = FakeEventPublisher()
    service = _override_service(db_session, publisher=publisher)
    user_id = uuid.uuid4()

    override = await service.set_override(
        user_id=user_id, admin_user_id="admin-1",
        limits_override={"accounts": 5}, features_override={"workflow": {"follow_gate": True}}, note="Free-tier grant",
    )

    assert override["user_id"] == str(user_id)
    assert override["subscription_id"] is None  # no subscription existed to denormalize

    assert len(publisher.published) == 1
    event = publisher.published[0]
    assert event.event_name == "entitlement.changed"
    assert event.subscription_id is None
    assert event.subscription_active is False
    assert event.limits["accounts"] == 5  # free-tier default overridden
    assert event.features["workflow"]["follow_gate"] is True  # free-tier default overridden

    fetched = await service.get_override(user_id=user_id)
    assert fetched["features_override"] == {"workflow": {"follow_gate": True}}


async def test_minus_one_and_zero_pass_through_the_override_unchanged(db_session):
    """-1 (unlimited) and 0 (disabled) are just integers to the merge -
    sentinel interpretation happens downstream, at enforcement time - but
    this pins that the merge itself never mangles either value."""
    plan = await _make_enterprise_like_plan(db_session, limits={"accounts": -1, "automation_runs": 100})
    publisher = FakeEventPublisher()
    subscription = await _assign(db_session, publisher=publisher, plan=plan)
    service = _override_service(db_session, publisher=publisher)
    publisher.published.clear()

    await service.set_override(
        user_id=subscription.user_id, admin_user_id="admin-1",
        limits_override={"automation_runs": 0, "monthly_dm": -1}, features_override={}, note=None,
    )

    effective = publisher.published[0].limits
    assert effective["accounts"] == -1  # untouched plan default, still unlimited
    assert effective["automation_runs"] == 0  # explicitly disabled via override
    assert effective["monthly_dm"] == -1  # override itself set to unlimited


async def test_existing_subscription_with_no_override_row_behaves_exactly_as_before(db_session):
    """The acceptance-criteria case: a subscription created before Phase 3
    (or simply never given an override) must publish exactly plan.limits,
    unchanged - `EntitlementOverrideRepository.get_by_subscription_id`
    returning None must never be mistaken for `{}`-the-override (a no-op
    override) vs "no override exists" - both happen to merge identically,
    but this pins that the codepath handles "never had one" cleanly."""
    plan = await _make_enterprise_like_plan(db_session, limits={"accounts": 7, "monthly_dm": 12345})
    publisher = FakeEventPublisher()

    subscription = await _assign(db_session, publisher=publisher, plan=plan)

    entitlement_event = next(e for e in publisher.published if e.event_name == "entitlement.changed")
    assert entitlement_event.limits == plan.limits
