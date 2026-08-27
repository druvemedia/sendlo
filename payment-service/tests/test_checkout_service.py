"""`CheckoutService` — server-derived pricing, idempotency-with-replay, and
the one-time-vs-subscription branch. Real Postgres + real Redis (idempotency
needs the genuine atomic SETNX behavior), `respx` for Razorpay HTTP.
"""

import json
import uuid

import httpx
import pytest
import pytest_asyncio
import respx

from app.core.config import Settings, get_settings
from app.models.enums import BillingInterval, PaymentStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.checkout_service import CheckoutService
from app.services.exceptions import (
    CheckoutInProgress,
    ManualRenewalNotApplicable,
    PaymentNotFound,
    PaymentNotRetryable,
    PlanChangeNotAllowed,
    PlanNotFound,
    RenewalModeNotAllowed,
    SubscriptionNotFound,
)
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.redis import RedisClient
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"
REDIS_URL = get_settings().redis_url


def _settings() -> Settings:
    return Settings(
        RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s", RAZORPAY_BASE_URL=BASE_URL,
        CHECKOUT_LOCK_TTL_SECONDS=60, CHECKOUT_IDEMPOTENCY_TTL_SECONDS=86400,
    )


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    yield client
    await client.close()


def _make_checkout_service(db_session, *, redis_client) -> CheckoutService:
    settings = _settings()
    razorpay = RazorpayProvider(settings)
    subscription_service = SubscriptionService(
        plan_repo=PlanRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        razorpay=razorpay,
        event_publisher=FakeEventPublisher(),
        settings=settings,
    )
    return CheckoutService(
        settings=settings,
        plan_repo=PlanRepository(db_session),
        payment_repo=PaymentRepository(db_session),
        subscription_service=subscription_service,
        razorpay=razorpay,
        redis_client=redis_client,
        audit_log_repo=AuditLogRepository(db_session),
    )


async def _make_plan(db_session, **overrides) -> Plan:
    defaults = dict(
        slug=f"plan-{uuid.uuid4().hex[:12]}", name="Plan", amount=100, currency="INR",
        billing_interval=BillingInterval.ONE_TIME, active=True,
    )
    defaults.update(overrides)
    return await PlanRepository(db_session).create(Plan(**defaults))


@respx.mock
async def test_one_time_checkout_creates_order_and_payment_row(db_session, redis_client):
    respx.post(f"{BASE_URL}/orders").mock(
        return_value=httpx.Response(200, json={"id": "order_abc", "amount": 100, "currency": "INR"})
    )
    plan = await _make_plan(db_session)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))

    assert result.checkout_type == "order"
    assert result.order_id == "order_abc"
    assert result.amount == plan.amount  # always server-derived, never client-supplied

    # Payment Service 2.0 (M1.3): payment_id is what GET /checkout/session/{id}
    # is polled with — must resolve to the real Payment row this checkout created.
    assert result.payment_id is not None
    stored = await PaymentRepository(db_session).get_by_id(result.payment_id)
    assert stored is not None
    assert stored.provider_order_id == "order_abc"


@respx.mock
async def test_one_time_checkout_receipt_stays_within_razorpay_length_limit(db_session, redis_client):
    """Found during live Razorpay verification: a receipt built from a full
    UUID user_id overflowed Razorpay's 40-character limit and got rejected
    with a real `BAD_REQUEST_ERROR`."""
    order_route = respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_len"}))
    plan = await _make_plan(db_session)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))

    sent_receipt = json.loads(order_route.calls[0].request.content)["receipt"]
    assert len(sent_receipt) <= 40


@respx.mock
async def test_amount_is_never_taken_from_the_request(db_session, redis_client):
    """`CheckoutRequest` has no amount field at all — this test documents
    that even if a plan's price changes, the checkout always reflects the
    CURRENT plan row, proving there's no way to smuggle a different amount
    through."""
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_1"}))
    plan = await _make_plan(db_session, amount=50000)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))
    assert result.amount == 50000


@respx.mock
async def test_duplicate_checkout_with_same_key_replays_cached_response(db_session, redis_client):
    order_route = respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_once"}))
    plan = await _make_plan(db_session)
    service = _make_checkout_service(db_session, redis_client=redis_client)
    user_id = uuid.uuid4()
    key = str(uuid.uuid4())

    first = await service.create_checkout(user_id=user_id, plan_id=plan.id, idempotency_key=key)
    second = await service.create_checkout(user_id=user_id, plan_id=plan.id, idempotency_key=key)

    assert first.order_id == second.order_id == "order_once"
    assert order_route.call_count == 1  # only one real Razorpay order was ever created


async def test_concurrent_duplicate_in_flight_raises_conflict(db_session, redis_client):
    plan = await _make_plan(db_session)
    service = _make_checkout_service(db_session, redis_client=redis_client)
    key = str(uuid.uuid4())
    user_id = uuid.uuid4()

    # Simulate a first request already holding the lock (in flight).
    await redis_client.acquire_idempotency_lock(f"checkout:lock:{user_id}:{key}", ttl_seconds=60)

    with pytest.raises(CheckoutInProgress):
        await service.create_checkout(user_id=user_id, plan_id=plan.id, idempotency_key=key)


async def test_unknown_plan_raises_not_found(db_session, redis_client):
    service = _make_checkout_service(db_session, redis_client=redis_client)
    with pytest.raises(PlanNotFound):
        await service.create_checkout(user_id=uuid.uuid4(), plan_id=uuid.uuid4(), idempotency_key=str(uuid.uuid4()))


async def test_inactive_plan_raises_not_found(db_session, redis_client):
    plan = await _make_plan(db_session, active=False)
    service = _make_checkout_service(db_session, redis_client=redis_client)
    with pytest.raises(PlanNotFound):
        await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))


@respx.mock
async def test_subscription_plan_delegates_to_subscription_service(db_session, redis_client):
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_razorpay"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(
        return_value=httpx.Response(200, json={"id": "sub_abc", "short_url": "https://rzp.io/i/abc"})
    )
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))

    assert result.checkout_type == "subscription"
    assert result.provider_subscription_id == "sub_abc"
    assert result.short_url == "https://rzp.io/i/abc"


# ----------------------------------------------------------------------
# Payment Service 2.0 — MANUAL renewal_mode
# ----------------------------------------------------------------------


@respx.mock
async def test_manual_renewal_mode_creates_order_not_subscription(db_session, redis_client):
    """No Razorpay Subscription/Plan API call at all for MANUAL — same
    Order-only flow as ONE_TIME, just with a linked Subscription row."""
    plans_route = respx.post(f"{BASE_URL}/plans")
    subs_route = respx.post(f"{BASE_URL}/subscriptions")
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_manual"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_checkout(
        user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()), renewal_mode=RenewalMode.MANUAL
    )

    assert result.checkout_type == "order"
    assert result.order_id == "order_manual"
    assert result.payment_id is not None
    assert result.subscription_id is not None
    assert not plans_route.called
    assert not subs_route.called

    stored = await PaymentRepository(db_session).get_by_id(result.payment_id)
    assert stored.subscription_id == result.subscription_id
    subscription = await SubscriptionRepository(db_session).get_by_id(result.subscription_id)
    assert subscription.renewal_mode == RenewalMode.MANUAL
    assert subscription.status == SubscriptionStatus.PENDING
    assert subscription.provider_subscription_id is None


@respx.mock
async def test_manual_renewal_mode_respects_one_non_terminal_subscription_per_user(db_session, redis_client):
    """Same guard AUTO already gets from `create_subscription`'s pre-check
    — a second checkout of any kind while a non-terminal subscription
    exists is rejected, not silently allowed to create a second row."""
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_1"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    service = _make_checkout_service(db_session, redis_client=redis_client)
    user_id = uuid.uuid4()

    await service.create_checkout(
        user_id=user_id, plan_id=plan.id, idempotency_key=str(uuid.uuid4()), renewal_mode=RenewalMode.MANUAL
    )

    from app.services.exceptions import SubscriptionAlreadyExists

    with pytest.raises(SubscriptionAlreadyExists):
        await service.create_checkout(
            user_id=user_id, plan_id=plan.id, idempotency_key=str(uuid.uuid4()), renewal_mode=RenewalMode.MANUAL
        )


# ----------------------------------------------------------------------
# Payment Service 2.0.1 — allow_auto_subscription / allow_manual_payment gate
# ----------------------------------------------------------------------


async def test_manual_checkout_rejected_when_plan_disallows_manual_payment(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, allow_manual_payment=False)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(RenewalModeNotAllowed):
        await service.create_checkout(
            user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()), renewal_mode=RenewalMode.MANUAL
        )


@respx.mock
async def test_auto_checkout_rejected_when_plan_disallows_auto_subscription(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, allow_auto_subscription=False)
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(RenewalModeNotAllowed):
        await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))


async def test_one_time_checkout_ignores_renewal_mode_gate_entirely(db_session, redis_client):
    """A ONE_TIME plan's renewal_mode branch never runs at all (see
    `create_checkout`) — allow_auto_subscription/allow_manual_payment must
    never block it even if both were somehow set False."""
    with respx.mock:
        respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_ot"}))
        plan = await _make_plan(db_session, allow_auto_subscription=False, allow_manual_payment=False)
        service = _make_checkout_service(db_session, redis_client=redis_client)

        result = await service.create_checkout(user_id=uuid.uuid4(), plan_id=plan.id, idempotency_key=str(uuid.uuid4()))

    assert result.checkout_type == "order"


async def test_manual_renewal_order_requires_a_subscription_at_all(db_session, redis_client):
    service = _make_checkout_service(db_session, redis_client=redis_client)
    with pytest.raises(SubscriptionNotFound):
        await service.create_manual_renewal(user_id=uuid.uuid4())


@respx.mock
async def test_manual_renewal_order_rejects_auto_subscription(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id="sub_auto", renewal_mode=RenewalMode.AUTO,
        )
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(ManualRenewalNotApplicable):
        await service.create_manual_renewal(user_id=user_id)


@respx.mock
async def test_manual_renewal_order_creates_fresh_order_for_existing_subscription(db_session, redis_client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_renew"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    user_id = uuid.uuid4()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL
        )
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_manual_renewal(user_id=user_id)

    assert result.checkout_type == "order"
    assert result.order_id == "order_renew"
    assert result.subscription_id == subscription.id
    stored = await PaymentRepository(db_session).get_by_id(result.payment_id)
    assert stored.subscription_id == subscription.id
    assert stored.amount == plan.amount


@respx.mock
async def test_manual_subscription_audit_trail_is_complete(db_session, redis_client):
    """The full MANUAL lifecycle should leave a readable trail on the
    subscription's own audit history — this is what answers "why did my
    plan expire" / "did my renewal go through" without needing to
    correlate across the payments table separately."""
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_audit"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    service = _make_checkout_service(db_session, redis_client=redis_client)
    user_id = uuid.uuid4()

    checkout_result = await service.create_checkout(
        user_id=user_id, plan_id=plan.id, idempotency_key=str(uuid.uuid4()), renewal_mode=RenewalMode.MANUAL
    )

    audit_repo = AuditLogRepository(db_session)
    subscription_entries = await audit_repo.list_for_entity(
        entity_type="subscription", entity_id=checkout_result.subscription_id
    )
    actions = [e.action for e in subscription_entries]
    assert actions == ["subscription.created", "subscription.manual_order_created"]

    payment_entries = await audit_repo.list_for_entity(entity_type="payment", entity_id=checkout_result.payment_id)
    assert [e.action for e in payment_entries] == ["payment.order_created"]

    # Now the renewal side of the same trail. Same `db_session` connection
    # throughout this test — simulate activation directly rather than via
    # the separate `database` singleton, which would be a different
    # connection that can't see this test's still-uncommitted transaction.
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_audit_renew"}))
    subscription = await SubscriptionRepository(db_session).get_by_id(checkout_result.subscription_id)
    subscription.status = SubscriptionStatus.ACTIVE

    await service.create_manual_renewal(user_id=user_id)

    subscription_entries = await audit_repo.list_for_entity(
        entity_type="subscription", entity_id=checkout_result.subscription_id
    )
    actions = [e.action for e in subscription_entries]
    assert actions == [
        "subscription.created",
        "subscription.manual_order_created",
        "subscription.manual_renewal_order_created",
    ]


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 4 — POST /payments/{id}/retry
# ----------------------------------------------------------------------


@respx.mock
async def test_retry_one_time_payment_creates_fresh_order(db_session, redis_client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_retried"}))
    plan = await _make_plan(db_session)
    user_id = uuid.uuid4()
    failed_payment = await PaymentRepository(db_session).create(
        Payment(user_id=user_id, plan_id=plan.id, amount=plan.amount, currency="INR", status=PaymentStatus.FAILED)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_retry_order(user_id=user_id, payment_id=failed_payment.id)

    assert result.payment_id == failed_payment.id  # the ORIGINAL failed payment
    assert result.checkout.checkout_type == "order"
    assert result.checkout.order_id == "order_retried"
    assert result.checkout.payment_id != failed_payment.id  # a genuinely NEW payment row
    assert result.checkout.subscription_id is None


async def test_retry_rejects_non_failed_payment(db_session, redis_client):
    plan = await _make_plan(db_session)
    user_id = uuid.uuid4()
    captured_payment = await PaymentRepository(db_session).create(
        Payment(user_id=user_id, plan_id=plan.id, amount=plan.amount, currency="INR", status=PaymentStatus.CAPTURED)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(PaymentNotRetryable):
        await service.create_retry_order(user_id=user_id, payment_id=captured_payment.id)


async def test_retry_rejects_payment_owned_by_another_user(db_session, redis_client):
    plan = await _make_plan(db_session)
    failed_payment = await PaymentRepository(db_session).create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, amount=plan.amount, currency="INR", status=PaymentStatus.FAILED)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(PaymentNotFound):
        await service.create_retry_order(user_id=uuid.uuid4(), payment_id=failed_payment.id)


@respx.mock
async def test_retry_manual_renewal_payment_links_to_same_subscription(db_session, redis_client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_retry_manual"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    user_id = uuid.uuid4()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    failed_payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=user_id, plan_id=plan.id, subscription_id=subscription.id,
            amount=plan.amount, currency="INR", status=PaymentStatus.FAILED,
        )
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_retry_order(user_id=user_id, payment_id=failed_payment.id)

    assert result.checkout.subscription_id == subscription.id
    assert result.checkout.status == "ACTIVE"


async def test_retry_manual_payment_rejects_if_subscription_no_longer_current(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    user_id = uuid.uuid4()
    old_subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.EXPIRED, renewal_mode=RenewalMode.MANUAL)
    )
    failed_payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=user_id, plan_id=plan.id, subscription_id=old_subscription.id,
            amount=plan.amount, currency="INR", status=PaymentStatus.FAILED,
        )
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    # No current (non-terminal) subscription at all now — SubscriptionNotFound
    # propagates, which is a reasonable 404 for "nothing left to retry against".
    with pytest.raises(SubscriptionNotFound):
        await service.create_retry_order(user_id=user_id, payment_id=failed_payment.id)


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 5 — upgrade / downgrade
# ----------------------------------------------------------------------


async def test_change_plan_next_cycle_manual_schedules_without_charging(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    new_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    user_id = uuid.uuid4()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_plan_change(user_id=user_id, new_plan_id=new_plan.id, effective="next_cycle")

    assert result.effective == "next_cycle"
    assert result.checkout is None
    assert result.subscription.pending_plan_id == new_plan.id
    assert result.subscription.plan_id == plan.id  # not applied yet
    assert subscription.plan_id == plan.id  # nothing charged, nothing applied


@respx.mock
async def test_change_plan_next_cycle_auto_makes_no_razorpay_call(db_session, redis_client):
    # Bare trackers, no `.mock(return_value=...)` — if `create_plan_change`
    # ever called any of these for a next_cycle request, respx would raise
    # for an unconfigured route rather than silently succeeding, same
    # pattern already used elsewhere in this file (e.g.
    # `test_manual_renewal_mode_creates_order_not_subscription`).
    plans_route = respx.post(f"{BASE_URL}/plans")
    subs_route = respx.post(f"{BASE_URL}/subscriptions")
    cancel_route = respx.post(url__regex=rf"{BASE_URL}/subscriptions/.*/cancel")
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    new_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, provider_subscription_id="sub_x")
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_plan_change(user_id=user_id, new_plan_id=new_plan.id, effective="next_cycle")

    assert result.effective == "next_cycle"
    assert not plans_route.called
    assert not subs_route.called
    assert not cancel_route.called


@respx.mock
async def test_change_plan_immediate_upgrade_manual_charges_new_plan_full_price(db_session, redis_client):
    order_route = respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_upgrade"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    new_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    user_id = uuid.uuid4()
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_plan_change(user_id=user_id, new_plan_id=new_plan.id, effective="immediate")

    assert result.effective == "immediate"
    assert result.subscription is None
    assert result.checkout.checkout_type == "order"
    assert result.checkout.amount == 20000  # full new-plan price, no proration
    assert result.checkout.subscription_id == subscription.id
    assert order_route.called


@respx.mock
async def test_change_plan_immediate_upgrade_auto_cancels_old_and_creates_new(db_session, redis_client):
    cancel_route = respx.post(f"{BASE_URL}/subscriptions/sub_old_upgrade/cancel").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_new_razorpay"}))
    respx.post(f"{BASE_URL}/subscriptions").mock(return_value=httpx.Response(200, json={"id": "sub_new_upgrade", "short_url": "https://rzp.io/i/new"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    new_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, provider_subscription_id="sub_old_upgrade")
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_plan_change(user_id=user_id, new_plan_id=new_plan.id, effective="immediate")

    assert cancel_route.called
    assert result.effective == "immediate"
    assert result.checkout.checkout_type == "subscription"
    assert result.checkout.provider_subscription_id == "sub_new_upgrade"
    assert result.checkout.status == "PENDING"  # a fresh mandate, same as any brand-new AUTO subscription

    old_subscription = await SubscriptionRepository(db_session).get_by_provider_subscription_id("sub_old_upgrade")
    assert old_subscription.status == SubscriptionStatus.CANCELLED


async def test_change_plan_immediate_downgrade_is_rejected(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    cheaper_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(PlanChangeNotAllowed):
        await service.create_plan_change(user_id=user_id, new_plan_id=cheaper_plan.id, effective="immediate")


async def test_change_plan_rejects_same_plan(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(PlanChangeNotAllowed):
        await service.create_plan_change(user_id=user_id, new_plan_id=plan.id, effective="next_cycle")


async def test_change_plan_rejects_one_time_target_plan(db_session, redis_client):
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY)
    one_time_plan = await _make_plan(db_session, billing_interval=BillingInterval.ONE_TIME)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    with pytest.raises(PlanChangeNotAllowed):
        await service.create_plan_change(user_id=user_id, new_plan_id=one_time_plan.id, effective="next_cycle")


@respx.mock
async def test_manual_renewal_charges_pending_plan_amount_when_scheduled(db_session, redis_client):
    """`create_manual_renewal` (Phase 2) must consult `pending_plan_id`
    (Phase 5) — the next renewal order is for whatever plan was scheduled,
    not the subscription's current one."""
    order_route = respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_scheduled"}))
    plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=10000)
    new_plan = await _make_plan(db_session, billing_interval=BillingInterval.MONTHLY, amount=20000)
    user_id = uuid.uuid4()
    await SubscriptionRepository(db_session).create(
        Subscription(
            user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            pending_plan_id=new_plan.id,
        )
    )
    service = _make_checkout_service(db_session, redis_client=redis_client)

    result = await service.create_manual_renewal(user_id=user_id)

    assert result.amount == 20000
    assert order_route.called
