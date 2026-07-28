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

from app.core.config import Settings
from app.models.enums import BillingInterval, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import SubscriptionAlreadyExists, SubscriptionAlreadyTerminal, SubscriptionNotFound
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.event_bus import (
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
)
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.utils import utcnow
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL, SUBSCRIPTION_TOTAL_COUNT=1200)


def _make_service(db_session, *, publisher: FakeEventPublisher | None = None) -> SubscriptionService:
    settings = _settings()
    return SubscriptionService(
        plan_repo=PlanRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        razorpay=RazorpayProvider(settings),
        event_publisher=publisher or FakeEventPublisher(),
        settings=settings,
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


async def test_mark_past_due_flips_entitlement_to_inactive(db_session):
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
    assert len(events) == 1
    assert events[0].subscription_active is False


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
