"""`SubscriptionService` — trial vs no-trial creation, lazy Razorpay Plan
caching, the corrected cancel/resume design, and every `mark_*`
provider-driven transition. Real Postgres (via `db_session`), `respx` for
Razorpay HTTP, `FakeEventPublisher` for capturing what would be published.
"""

import json
import uuid

import httpx
import pytest
import respx

from datetime import UTC, datetime, timedelta

from app.core.config import Settings
from app.models.enums import BillingInterval, PaymentStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import (
    PlanChangeNotAllowed,
    SubscriptionAlreadyExists,
    SubscriptionAlreadyTerminal,
    SubscriptionNotFound,
)
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.event_bus import (
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionPastDueEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
)
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.utils import add_billing_period, utcnow
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL, SUBSCRIPTION_TOTAL_COUNT=1200)


def _make_service(
    db_session, *, publisher: FakeEventPublisher | None = None, with_payments: bool = False
) -> SubscriptionService:
    settings = _settings()
    return SubscriptionService(
        plan_repo=PlanRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        razorpay=RazorpayProvider(settings),
        event_publisher=publisher or FakeEventPublisher(),
        settings=settings,
        payment_repo=PaymentRepository(db_session) if with_payments else None,
    )


async def _make_plan(db_session, *, trial_days: int = 0) -> Plan:
    plan = Plan(
        slug=f"plan-{uuid.uuid4().hex[:12]}",
        name="Pro",
        amount=199900,
        currency="INR",
        billing_interval=BillingInterval.MONTHLY,
        trial_days=trial_days,
    )
    return await PlanRepository(db_session).create(plan)


@respx.mock
async def test_create_subscription_with_trial_starts_pending_with_start_at(db_session):
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_abc"}))
    sub_route = respx.post(f"{BASE_URL}/subscriptions").mock(
        return_value=httpx.Response(200, json={"id": "sub_abc", "short_url": "https://rzp.io/i/abc"})
    )
    plan = await _make_plan(db_session, trial_days=7)
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)

    subscription = await service.create_subscription(user_id=uuid.uuid4(), plan=plan)

    assert subscription.status == SubscriptionStatus.PENDING
    assert subscription.trial_end is not None
    assert b"start_at" in sub_route.calls[0].request.content
    published_names = [e.event_name for e in publisher.published]
    assert published_names == ["subscription.created", "entitlement.changed"]
    assert publisher.published[1].subscription_active is False  # still PENDING


@respx.mock
async def test_create_subscription_without_trial_omits_start_at(db_session):
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_abc"}))
    sub_route = respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_abc"}))
    plan = await _make_plan(db_session, trial_days=0)
    service = _make_service(db_session)

    subscription = await service.create_subscription(user_id=uuid.uuid4(), plan=plan)

    assert subscription.trial_end is None
    assert b"start_at" not in sub_route.calls[0].request.content


@respx.mock
async def test_provider_plan_is_created_once_and_cached(db_session):
    plan_route = respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_abc"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_1"}))
    plan = await _make_plan(db_session)
    service = _make_service(db_session)

    await service.create_subscription(user_id=uuid.uuid4(), plan=plan)
    assert plan_route.call_count == 1
    assert plan.provider_plan_id == "plan_abc"

    # A second subscriber checking out the SAME plan must not create a
    # second Razorpay Plan object.
    respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_2"}))
    await service.create_subscription(user_id=uuid.uuid4(), plan=plan)
    assert plan_route.call_count == 1


@respx.mock
async def test_duplicate_active_subscription_raises_conflict(db_session):
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_abc"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_abc"}))
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    await service.create_subscription(user_id=user_id, plan=plan)

    with pytest.raises(SubscriptionAlreadyExists):
        await service.create_subscription(user_id=user_id, plan=plan)


async def test_mark_authenticated_with_trial_enters_trial_and_publishes_trial_started(db_session):
    plan = await _make_plan(db_session, trial_days=7)
    subscription_repo = SubscriptionRepository(db_session)
    subscription = await subscription_repo.create(
        Subscription(
            user_id=uuid.uuid4(),
            plan_id=plan.id,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.PENDING,
            trial_end=utcnow().replace(year=utcnow().year + 1),
        )
    )
    service = _make_service(db_session)

    events = await service.mark_authenticated(provider_subscription_id=subscription.provider_subscription_id)

    assert subscription.status == SubscriptionStatus.TRIAL
    assert [type(e) for e in events] == [TrialStartedEvent, type(events[1])]
    assert events[1].subscription_active is True
    assert events[1].trial is True


async def test_mark_authenticated_is_idempotent_when_not_pending(db_session):
    plan = await _make_plan(db_session)
    subscription_repo = SubscriptionRepository(db_session)

    subscription = await subscription_repo.create(
        Subscription(
            user_id=uuid.uuid4(),
            plan_id=plan.id,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_authenticated(provider_subscription_id=subscription.provider_subscription_id)
    assert events == []


async def test_mark_activated_guards_against_already_active(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_activated(provider_subscription_id=subscription.provider_subscription_id, current_period_end=None)
    assert events == []


async def test_mark_activated_from_trial_publishes_trial_ended_converted(db_session):
    plan = await _make_plan(db_session, trial_days=7)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.TRIAL, trial_end=utcnow(),
        )
    )
    service = _make_service(db_session)

    events = await service.mark_activated(provider_subscription_id=subscription.provider_subscription_id, current_period_end=None)

    assert subscription.status == SubscriptionStatus.ACTIVE
    event_types = [type(e) for e in events]
    assert TrialEndedEvent in event_types
    assert SubscriptionActivatedEvent in event_types
    trial_ended = next(e for e in events if isinstance(e, TrialEndedEvent))
    assert trial_ended.converted is True


async def test_mark_renewed_is_guarded_until_active(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.PENDING,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_renewed(
        provider_subscription_id=subscription.provider_subscription_id,
        payment_id=uuid.uuid4(), amount=100, currency="INR", current_period_end=None,
    )
    assert events == []


async def test_mark_renewed_when_active_publishes_renewed_event(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    service = _make_service(db_session)
    payment_id = uuid.uuid4()

    events = await service.mark_renewed(
        provider_subscription_id=subscription.provider_subscription_id,
        payment_id=payment_id, amount=199900, currency="INR", current_period_end=None,
    )

    renewed = next(e for e in events if isinstance(e, SubscriptionRenewedEvent))
    assert renewed.payment_id == str(payment_id)
    assert renewed.amount == 199900


async def test_mark_past_due_without_a_period_end_fails_entitlement_closed(db_session):
    """Payment Service 2.0, Phase 4: `mark_past_due` only computes
    `grace_until` when `current_period_end` is known — a subscription with
    no period data at all (this fixture's edge case; shouldn't happen for a
    real activated subscription) has nothing to grant grace against, so
    entitlement fails closed rather than defaulting to "active forever"."""
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)

    assert subscription.status == SubscriptionStatus.PAST_DUE
    assert subscription.grace_until is None
    assert [e.event_name for e in events] == ["entitlement.changed", "subscription.past_due"]
    assert events[0].subscription_active is False
    assert events[1].grace_until is None  # no deadline to announce: the notification says "now"


@respx.mock
async def test_cancel_at_period_end_is_local_only_no_razorpay_call(db_session):
    cancel_route = respx.post(f"{BASE_URL}/subscriptions/sub_abc/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.ACTIVE)
    )
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)

    result = await service.cancel_subscription(user_id=subscription.user_id, cancel_at_period_end=True)

    assert result.cancel_at_period_end is True
    assert result.status == SubscriptionStatus.ACTIVE  # unchanged until period end
    assert not cancel_route.called
    assert publisher.published == []


@respx.mock
async def test_cancel_immediate_calls_razorpay_and_publishes_cancelled(db_session):
    respx.post(f"{BASE_URL}/subscriptions/sub_abc/cancel").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.ACTIVE)
    )
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)

    result = await service.cancel_subscription(user_id=subscription.user_id, cancel_at_period_end=False)

    assert result.status == SubscriptionStatus.CANCELLED
    assert result.cancelled_at is not None
    assert any(isinstance(e, SubscriptionCancelledEvent) for e in publisher.published)


# ----------------------------------------------------------------------
# Admin Cancel + Refund
# ----------------------------------------------------------------------


@respx.mock
async def test_admin_cancel_without_refund_calls_razorpay_cancel_only(db_session):
    cancel_route = respx.post(f"{BASE_URL}/subscriptions/sub_admin1/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_admin1",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher, with_payments=True)

    result = await service.admin_cancel_and_refund(
        subscription_id=subscription.id, admin_user_id="admin-1", refund=False, reason="creator requested"
    )

    assert result.status == SubscriptionStatus.CANCELLED
    assert cancel_route.called
    assert any(isinstance(e, SubscriptionCancelledEvent) for e in publisher.published)


@respx.mock
async def test_admin_cancel_with_refund_calls_razorpay_refund_on_latest_captured_payment(db_session):
    respx.post(f"{BASE_URL}/subscriptions/sub_admin2/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    refund_route = respx.post(f"{BASE_URL}/payments/pay_captured2/refund").mock(
        return_value=httpx.Response(200, json={"id": "rfnd_1", "status": "processed"})
    )
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_admin2",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    # An older, superseded payment - must NOT be the one refunded. Explicit,
    # clearly-separated `captured_at` values: both rows are created in the
    # same transaction, and Postgres's `now()` is transaction-scoped, so
    # relying on a server-default timestamp here would make the "latest"
    # ordering non-deterministic between the two.
    await PaymentRepository(db_session).create(
        Payment(
            user_id=subscription.user_id, plan_id=plan.id, subscription_id=subscription.id,
            provider_payment_id="pay_captured1", amount=plan.amount, status=PaymentStatus.CAPTURED,
            captured_at=datetime(2024, 1, 1, tzinfo=UTC),
        )
    )
    await PaymentRepository(db_session).create(
        Payment(
            user_id=subscription.user_id, plan_id=plan.id, subscription_id=subscription.id,
            provider_payment_id="pay_captured2", amount=plan.amount, status=PaymentStatus.CAPTURED,
            captured_at=datetime(2024, 1, 2, tzinfo=UTC),
        )
    )
    service = _make_service(db_session, with_payments=True)

    result = await service.admin_cancel_and_refund(
        subscription_id=subscription.id, admin_user_id="admin-1", refund=True, reason=None
    )

    assert result.status == SubscriptionStatus.CANCELLED
    assert refund_route.called
    assert json.loads(refund_route.calls.last.request.content) == {}  # no amount => full refund


@respx.mock
async def test_admin_cancel_with_refund_but_no_captured_payment_still_cancels(db_session):
    """No refund route is mocked at all here on purpose - if `create_refund`
    were ever called (a bug), respx would raise for the unmocked request and
    fail this test; the absence of that failure IS the assertion that no
    refund call happened."""
    respx.post(f"{BASE_URL}/subscriptions/sub_admin3/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_admin3",
            status=SubscriptionStatus.ACTIVE,
        )
    )
    service = _make_service(db_session, with_payments=True)

    result = await service.admin_cancel_and_refund(
        subscription_id=subscription.id, admin_user_id="admin-1", refund=True, reason=None
    )

    assert result.status == SubscriptionStatus.CANCELLED


async def test_admin_cancel_manual_subscription_never_calls_razorpay_cancel(db_session):
    """MANUAL renewal mode (e.g. admin_assign_plan's Enterprise path) has no
    provider_subscription_id - Sendlo is the sole authority, same reasoning
    enter_manual_grace/mark_manual_abandoned already apply."""
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id=None,
            status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
        )
    )
    service = _make_service(db_session, with_payments=True)

    result = await service.admin_cancel_and_refund(
        subscription_id=subscription.id, admin_user_id="admin-1", refund=False, reason=None
    )

    assert result.status == SubscriptionStatus.CANCELLED  # no respx mock registered at all - would raise if called


async def test_admin_cancel_on_already_terminal_subscription_raises(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.CANCELLED)
    )
    service = _make_service(db_session, with_payments=True)

    with pytest.raises(SubscriptionAlreadyTerminal):
        await service.admin_cancel_and_refund(
            subscription_id=subscription.id, admin_user_id="admin-1", refund=False, reason=None
        )


async def test_admin_cancel_unknown_subscription_raises_not_found(db_session):
    service = _make_service(db_session, with_payments=True)

    with pytest.raises(SubscriptionNotFound):
        await service.admin_cancel_and_refund(
            subscription_id=uuid.uuid4(), admin_user_id="admin-1", refund=False, reason=None
        )


async def test_resume_clears_pending_cancellation_with_no_razorpay_call(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc",
            status=SubscriptionStatus.ACTIVE, cancel_at_period_end=True,
        )
    )
    service = _make_service(db_session)

    result = await service.resume_subscription(user_id=subscription.user_id)

    assert result.cancel_at_period_end is False
    assert result.status == SubscriptionStatus.ACTIVE


async def test_resume_without_pending_cancellation_raises_conflict(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)

    with pytest.raises(ConflictException):
        await service.resume_subscription(user_id=subscription.user_id)


async def test_cancel_on_already_terminal_subscription_raises(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.CANCELLED)
    )
    service = _make_service(db_session)

    with pytest.raises(SubscriptionAlreadyTerminal):
        await service.cancel_subscription(user_id=subscription.user_id)


async def test_cancel_for_user_who_never_subscribed_raises_not_found(db_session):
    service = _make_service(db_session)
    with pytest.raises(SubscriptionNotFound):
        await service.cancel_subscription(user_id=uuid.uuid4())


@respx.mock
async def test_enforce_period_end_cancellation_calls_razorpay_immediately(db_session):
    cancel_route = respx.post(f"{BASE_URL}/subscriptions/sub_abc/cancel").mock(
        return_value=httpx.Response(200, json={"status": "cancelled"})
    )
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc",
            status=SubscriptionStatus.ACTIVE, cancel_at_period_end=True,
        )
    )
    service = _make_service(db_session)

    events = await service.enforce_period_end_cancellation(subscription=subscription)

    assert cancel_route.called
    assert json.loads(cancel_route.calls[0].request.content) == {"cancel_at_cycle_end": 0}
    assert subscription.status == SubscriptionStatus.CANCELLED
    assert any(isinstance(e, SubscriptionCancelledEvent) for e in events)


async def test_mark_expired_publishes_expired_event(db_session):
    plan = await _make_plan(db_session)

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.PAST_DUE)
    )
    service = _make_service(db_session)

    events = await service.mark_expired(provider_subscription_id="sub_abc", expired_at=utcnow())

    assert subscription.status == SubscriptionStatus.EXPIRED
    assert any(isinstance(e, SubscriptionExpiredEvent) for e in events)


async def test_get_current_subscription_404_when_none(db_session):
    service = _make_service(db_session)
    with pytest.raises(SubscriptionNotFound):
        await service.get_current_subscription(user_id=uuid.uuid4())


# ----------------------------------------------------------------------
# Payment Service 2.0 — MANUAL renewal_mode
# ----------------------------------------------------------------------


async def test_create_manual_subscription_has_no_provider_id_or_trial(db_session):
    plan = await _make_plan(db_session, trial_days=7)  # trial_days set, but MANUAL must ignore it
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)

    subscription = await service.create_manual_subscription(user_id=uuid.uuid4(), plan=plan)

    assert subscription.status == SubscriptionStatus.PENDING
    assert subscription.renewal_mode == RenewalMode.MANUAL
    assert subscription.provider_subscription_id is None
    assert subscription.trial_end is None
    published_names = [e.event_name for e in publisher.published]
    assert published_names == ["subscription.created", "entitlement.changed"]
    assert publisher.published[1].subscription_active is False  # still PENDING


async def test_create_manual_subscription_respects_one_non_terminal_per_user(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    user_id = uuid.uuid4()

    await service.create_manual_subscription(user_id=user_id, plan=plan)

    with pytest.raises(SubscriptionAlreadyExists):
        await service.create_manual_subscription(user_id=user_id, plan=plan)


async def test_manual_payment_captured_while_pending_activates(db_session):
    plan = await _make_plan(db_session)  # MONTHLY
    service = _make_service(db_session)
    subscription = await service.create_manual_subscription(user_id=uuid.uuid4(), plan=plan)
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)

    events = await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )

    assert subscription.status == SubscriptionStatus.ACTIVE
    assert subscription.current_period_start is not None
    # Calendar-based +1 month, not a fixed 30-day offset — same helper the
    # implementation itself uses, so this asserts behavior, not a duplicated
    # re-implementation of the date math.
    expected_end = add_billing_period(subscription.current_period_start, interval="MONTHLY")
    assert subscription.current_period_end == expected_end
    assert events[0].event_name == "subscription.activated"
    assert events[1].subscription_active is True


async def test_manual_payment_captured_while_active_renews_additively_from_old_end(db_session):
    """The bug found during planning: renewing before expiry must extend
    from the OLD `current_period_end`, never from `now()` — otherwise
    renewing 5 days early would lose those 5 days."""
    plan = await _make_plan(db_session)
    service = _make_service(db_session)

    old_end = utcnow() + timedelta(days=5)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            renewal_mode=RenewalMode.MANUAL, current_period_start=old_end - timedelta(days=25),
            current_period_end=old_end,
        )
    )

    events = await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )

    # New end is one calendar month past the OLD end, not past `now()`.
    assert subscription.current_period_end > old_end
    assert (subscription.current_period_end - old_end).days >= 27  # ~1 month, allowing for month-length variance
    assert subscription.status == SubscriptionStatus.ACTIVE
    assert any(e.event_name == "subscription.renewed" for e in events)


async def test_manual_payment_captured_clears_past_due_grace_on_renewal(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    old_end = utcnow() - timedelta(days=1)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            renewal_mode=RenewalMode.MANUAL, current_period_end=old_end,
            grace_until=old_end + timedelta(days=3),
        )
    )

    await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )

    assert subscription.status == SubscriptionStatus.ACTIVE
    assert subscription.grace_until is None


async def test_manual_payment_captured_is_a_no_op_for_terminal_subscription(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.EXPIRED, renewal_mode=RenewalMode.MANUAL
        )
    )

    events = await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )
    assert events == []


async def test_manual_payment_captured_is_a_no_op_for_auto_subscription(db_session):
    """AUTO subscriptions' charges never reach this method in production
    (they go through `mark_renewed` via `subscription.charged` instead) —
    defensive no-op if it's ever called for one anyway."""
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING,
            provider_subscription_id="sub_auto", renewal_mode=RenewalMode.AUTO,
        )
    )

    events = await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )
    assert events == []


async def test_mark_manual_abandoned_expires_with_no_razorpay_call(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL
        )
    )

    events = await service.mark_manual_abandoned(subscription)

    assert subscription.status == SubscriptionStatus.EXPIRED
    assert any(e.event_name == "subscription.expired" for e in events)


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 4 — grace period
# ----------------------------------------------------------------------


async def test_mark_past_due_sets_grace_until(db_session):
    plan = await _make_plan(db_session)
    period_end = utcnow()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", current_period_end=period_end,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)

    assert subscription.status == SubscriptionStatus.PAST_DUE
    assert subscription.grace_until is not None
    assert subscription.grace_until > period_end
    # The mainline case: a real grace_until was computed, so entitlement
    # stays active the instant PAST_DUE starts — this is the whole point
    # of Phase 4's grace period, distinct from the no-period-data edge case
    # covered by `test_mark_past_due_without_a_period_end_fails_entitlement_closed`.
    assert events[0].subscription_active is True


# ----------------------------------------------------------------------
# Unified Notifications: `subscription.past_due`
# ----------------------------------------------------------------------


async def test_mark_past_due_publishes_past_due_after_the_entitlement_snapshot(db_session):
    plan = await _make_plan(db_session)
    period_end = utcnow() - timedelta(hours=2)
    user_id = uuid.uuid4()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.AUTO,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", current_period_end=period_end,
        )
    )
    service = _make_service(db_session)

    events = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)

    # Entitlement first, exactly as before this event existed.
    assert [e.event_name for e in events] == ["entitlement.changed", "subscription.past_due"]
    past_due = events[1]
    assert isinstance(past_due, SubscriptionPastDueEvent)
    assert past_due.user_id == str(user_id)
    assert past_due.subscription_id == str(subscription.id)
    assert past_due.plan_id == str(plan.id)
    assert past_due.previous_status == "ACTIVE"
    assert past_due.current_period_end == period_end
    assert past_due.grace_until == subscription.grace_until == events[0].effective_until
    assert (past_due.plan_name, past_due.billing_interval, past_due.amount, past_due.currency) == (
        "Pro", "MONTHLY", 199900, "INR",
    )
    assert past_due.renewal_mode == "AUTO"


async def test_a_trial_whose_first_charge_fails_reports_trial_as_previous_status(db_session):
    plan = await _make_plan(db_session, trial_days=7)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.TRIAL,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", current_period_end=utcnow(),
        )
    )

    events = await _make_service(db_session).mark_past_due(provider_subscription_id=subscription.provider_subscription_id)

    past_due = next(e for e in events if isinstance(e, SubscriptionPastDueEvent))
    assert past_due.previous_status == "TRIAL"


async def test_a_repeated_pending_webhook_publishes_no_second_past_due(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", current_period_end=utcnow(),
        )
    )
    service = _make_service(db_session)

    first = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)
    again = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)

    assert sum(isinstance(e, SubscriptionPastDueEvent) for e in first) == 1
    assert again == []


@pytest.mark.parametrize("renewal_mode", [RenewalMode.AUTO, RenewalMode.MANUAL])
async def test_a_subscription_set_to_end_at_period_end_is_never_told_payment_is_due(db_session, renewal_mode):
    """The owner chose not to renew. If the row still reaches PAST_DUE (a charge attempted before the
    period-end cancellation sweep ran, or that sweep failing for the row), entitlement behaves exactly as
    before, but no `subscription.past_due` is published."""
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=renewal_mode,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}" if renewal_mode == RenewalMode.AUTO else None,
            current_period_end=utcnow() - timedelta(hours=1), cancel_at_period_end=True,
        )
    )
    service = _make_service(db_session)

    if renewal_mode == RenewalMode.AUTO:
        events = await service.mark_past_due(provider_subscription_id=subscription.provider_subscription_id)
    else:
        events = await service.enter_manual_grace(subscription)

    assert subscription.status == SubscriptionStatus.PAST_DUE
    assert [e.event_name for e in events] == ["entitlement.changed"]
    assert events[0].subscription_active is True


async def test_other_transitions_do_not_publish_past_due(db_session):
    plan = await _make_plan(db_session)
    past_due = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE, renewal_mode=RenewalMode.MANUAL,
            grace_until=utcnow() - timedelta(minutes=1),
        )
    )
    halted = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        )
    )
    service = _make_service(db_session)

    events = [
        *await service.mark_manual_expired_after_grace(past_due),
        *await service.mark_expired(provider_subscription_id=halted.provider_subscription_id, expired_at=utcnow()),
    ]

    assert events and not any(isinstance(e, SubscriptionPastDueEvent) for e in events)


async def test_mark_activated_clears_grace_until_on_reactivation(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", grace_until=utcnow() + timedelta(days=1),
        )
    )
    service = _make_service(db_session)

    await service.mark_activated(provider_subscription_id=subscription.provider_subscription_id, current_period_end=None)

    assert subscription.status == SubscriptionStatus.ACTIVE
    assert subscription.grace_until is None


async def test_entitlement_active_while_past_due_within_grace(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", grace_until=utcnow() + timedelta(days=2),
        )
    )
    service = _make_service(db_session)

    entitlement = await service._entitlement_event(subscription)

    assert entitlement.subscription_active is True


# Follow Gate / Phase 2 — Scenario D: a subscription pointing at a plan with
# follow_gate entitled produces an EntitlementChangedEvent carrying that
# feature - this is the exact mechanism an upgrade (Free -> a plan with
# follow_gate=True) makes available with no manual intervention, since
# _entitlement_event is recomputed live from the plan row on every call.
async def test_entitlement_event_carries_the_plans_current_features(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(
            slug=f"plan-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
            features={"workflow": {"follow_gate": True}},
        )
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)

    entitlement = await service._entitlement_event(subscription)

    assert entitlement.features == {"workflow": {"follow_gate": True}}


async def test_entitlement_event_reflects_plan_after_admin_disables_the_feature(db_session):
    """Scenario F (admin toggle, true -> false half): the event is always
    computed live from the plan row - no caching in subscription_service
    itself - so an admin's PATCH to Plan.features is what an existing
    subscriber's next entitlement event reflects, without any extra code."""
    plan = await PlanRepository(db_session).create(
        Plan(
            slug=f"plan-{uuid.uuid4().hex[:12]}", name="Pro", amount=199900, currency="INR",
            billing_interval=BillingInterval.MONTHLY,
            features={"workflow": {"follow_gate": True}},
        )
    )
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)
    assert (await service._entitlement_event(subscription)).features == {"workflow": {"follow_gate": True}}

    # Simulates an admin's PATCH /admin/plans/{id} turning the feature off.
    plan.features = {"workflow": {"follow_gate": False}}
    await PlanRepository(db_session).save(plan)

    entitlement = await service._entitlement_event(subscription)
    assert entitlement.features == {"workflow": {"follow_gate": False}}


async def test_entitlement_inactive_once_grace_has_passed(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}", grace_until=utcnow() - timedelta(minutes=1),
        )
    )
    service = _make_service(db_session)

    entitlement = await service._entitlement_event(subscription)

    assert entitlement.subscription_active is False


async def test_enter_manual_grace_transitions_active_to_past_due(db_session):
    plan = await _make_plan(db_session)
    period_end = utcnow() - timedelta(hours=1)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            renewal_mode=RenewalMode.MANUAL, current_period_end=period_end,
        )
    )
    service = _make_service(db_session)

    events = await service.enter_manual_grace(subscription)

    assert subscription.status == SubscriptionStatus.PAST_DUE
    assert subscription.grace_until is not None
    assert subscription.grace_until > period_end
    entitlement = next(e for e in events if e.event_name == "entitlement.changed")
    assert entitlement.subscription_active is True  # still within grace the instant it starts
    # Unified Notifications: the owner is told the renewal is due, after the entitlement snapshot.
    assert [e.event_name for e in events] == ["entitlement.changed", "subscription.past_due"]
    past_due = events[1]
    assert past_due.previous_status == "ACTIVE"
    assert past_due.renewal_mode == "MANUAL"
    assert past_due.user_id == str(subscription.user_id)
    assert past_due.current_period_end == period_end
    assert past_due.grace_until == subscription.grace_until


async def test_mark_manual_expired_after_grace_transitions_to_expired(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            renewal_mode=RenewalMode.MANUAL, grace_until=utcnow() - timedelta(minutes=1),
        )
    )
    service = _make_service(db_session)

    events = await service.mark_manual_expired_after_grace(subscription)

    assert subscription.status == SubscriptionStatus.EXPIRED
    assert subscription.grace_until is None
    assert any(e.event_name == "subscription.expired" for e in events)


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 5 — upgrade / downgrade
# ----------------------------------------------------------------------


async def test_request_plan_change_sets_pending_plan_id(db_session):
    plan = await _make_plan(db_session)
    new_plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_service(db_session)

    updated = await service.request_plan_change(user_id=subscription.user_id, new_plan=new_plan)

    assert updated.pending_plan_id == new_plan.id
    assert updated.plan_id == plan.id  # unchanged until it's actually applied


async def test_request_plan_change_rejects_same_plan(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_service(db_session)

    with pytest.raises(PlanChangeNotAllowed):
        await service.request_plan_change(user_id=subscription.user_id, new_plan=plan)


@respx.mock
async def test_apply_auto_plan_change_cancels_old_and_creates_new(db_session):
    cancel_route = respx.post(f"{BASE_URL}/subscriptions/sub_old/cancel").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_new_razorpay"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_new"}))
    old_plan = await _make_plan(db_session)
    new_plan = await _make_plan(db_session)
    publisher = FakeEventPublisher()
    service = _make_service(db_session, publisher=publisher)
    user_id = uuid.uuid4()

    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=user_id, plan_id=old_plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id="sub_old", pending_plan_id=new_plan.id,
        )
    )

    events = await service.apply_auto_plan_change(subscription)

    assert cancel_route.called
    assert subscription.status == SubscriptionStatus.CANCELLED
    assert subscription.pending_plan_id is None
    assert any(e.event_name == "subscription.cancelled" for e in events)
    # create_subscription publishes its own events directly (see its
    # docstring) — the new row + its SubscriptionCreatedEvent should exist
    # even though apply_auto_plan_change's own return value doesn't include it.
    new_subscription = await SubscriptionRepository(db_session).get_by_provider_subscription_id("sub_new")
    assert new_subscription is not None
    assert new_subscription.plan_id == new_plan.id
    assert any(e.event_name == "subscription.created" and e.plan_id == str(new_plan.id) for e in publisher.published)


async def test_manual_payment_captured_normal_renewal_keeps_same_plan(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    old_end = utcnow() + timedelta(days=5)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            renewal_mode=RenewalMode.MANUAL, current_period_end=old_end,
        )
    )

    await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR"
    )

    assert subscription.plan_id == plan.id
    assert subscription.current_period_end > old_end  # additive


async def test_manual_payment_captured_applies_scheduled_next_cycle_change(db_session):
    plan = await _make_plan(db_session)
    new_plan = await _make_plan(db_session)
    service = _make_service(db_session)
    old_end = utcnow() + timedelta(days=2)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            current_period_end=old_end, pending_plan_id=new_plan.id,
        )
    )

    # The renewal order was created for the PENDING plan's amount (see
    # CheckoutService.create_manual_renewal) — the captured payment's
    # plan_id reflects that, matching pending_plan_id.
    await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=new_plan.id, amount=new_plan.amount, currency="INR"
    )

    assert subscription.plan_id == new_plan.id
    assert subscription.pending_plan_id is None
    assert subscription.current_period_end > old_end  # still additive — this is a normal renewal cycle, not a reset


async def test_manual_payment_captured_immediate_upgrade_resets_period_from_now(db_session):
    plan = await _make_plan(db_session)
    new_plan = await _make_plan(db_session)
    service = _make_service(db_session)
    # Comfortably more than one billing period out, so a reset-from-now
    # (+1 month) is unambiguously earlier than this, not just close to it.
    old_end = utcnow() + timedelta(days=60)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            current_period_end=old_end,
        )
    )

    # No pending_plan_id set — this is an immediate-upgrade order (see
    # CheckoutService._create_immediate_upgrade), not a scheduled change.
    before = utcnow()
    await service.handle_manual_payment_captured(
        subscription_id=subscription.id, payment_id=uuid.uuid4(), plan_id=new_plan.id, amount=new_plan.amount, currency="INR"
    )

    assert subscription.plan_id == new_plan.id
    # Reset from NOW, not additive from the old (still-far-off) end date —
    # the confirmed "immediate upgrade forfeits remaining time" decision.
    assert subscription.current_period_start >= before
    assert subscription.current_period_end < old_end


# ----------------------------------------------------------------------
# hard_delete_subscription (Super Admin Control Plane project, Part C2)
# ----------------------------------------------------------------------


async def test_hard_delete_rejects_a_non_terminal_subscription(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )

    with pytest.raises(ConflictException):
        await service.hard_delete_subscription(subscription_id=subscription.id, admin_user_id="admin-1")

    assert await SubscriptionRepository(db_session).get_by_id(subscription.id) is not None


async def test_hard_delete_rejects_a_subscription_referenced_by_a_payment(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.CANCELLED, renewal_mode=RenewalMode.MANUAL
        )
    )
    await PaymentRepository(db_session).create(
        Payment(
            user_id=subscription.user_id, plan_id=plan.id, subscription_id=subscription.id,
            amount=plan.amount, currency="INR", status=PaymentStatus.CAPTURED,
        )
    )

    with pytest.raises(ConflictException):
        await service.hard_delete_subscription(subscription_id=subscription.id, admin_user_id="admin-1")

    # Not deleted — the payment record (and its billing context) survives.
    assert await SubscriptionRepository(db_session).get_by_id(subscription.id) is not None


async def test_hard_delete_succeeds_for_a_terminal_subscription_with_no_payment_history(db_session):
    plan = await _make_plan(db_session)
    service = _make_service(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.EXPIRED, renewal_mode=RenewalMode.MANUAL)
    )

    await service.hard_delete_subscription(subscription_id=subscription.id, admin_user_id="admin-1")

    assert await SubscriptionRepository(db_session).get_by_id(subscription.id) is None
    entries = await AuditLogRepository(db_session).list_for_entity(entity_type="subscription", entity_id=subscription.id)
    assert any(e.action == "subscription.hard_deleted" for e in entries)


async def test_hard_delete_raises_not_found_for_an_unknown_subscription(db_session):
    service = _make_service(db_session)
    with pytest.raises(SubscriptionNotFound):
        await service.hard_delete_subscription(subscription_id=uuid.uuid4(), admin_user_id="admin-1")
