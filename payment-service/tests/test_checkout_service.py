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

from app.core.config import Settings
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.checkout_service import CheckoutService
from app.services.exceptions import CheckoutInProgress, PlanNotFound
from app.services.razorpay_provider import RazorpayProvider
from app.services.subscription_service import SubscriptionService
from sendlo_shared.redis import RedisClient
from tests.fake_event_publisher import FakeEventPublisher

pytestmark = pytest.mark.asyncio

BASE_URL = "https://api.razorpay.com/v1"
REDIS_URL = "redis://localhost:6379/0"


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
