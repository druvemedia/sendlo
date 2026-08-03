"""API-layer tests for `POST /api/v1/checkout/order`, `POST
/api/v1/checkout/verify`, and `GET /api/v1/checkout/session/{id}` (Payment
Service 2.0, Phase 1)."""

import hashlib
import hmac
import uuid

import httpx
import pytest
import redis as sync_redis
import respx
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval, PaymentStatus, RenewalMode, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from sendlo_shared.security import create_access_token

BASE_URL = "https://api.razorpay.com/v1"


@pytest.fixture(autouse=True)
def _reset_checkout_rate_limit():
    """`TestClient` always presents the same fixed client IP ("testclient"),
    so the checkout rate limiter's Redis key (`ratelimit:checkout:testclient`)
    accumulates across every test in this file (and the E2E test) that hits
    this endpoint, within the shared 60s fixed window — flushing it before
    each test keeps these tests about checkout behavior, not rate limiting
    (that's covered separately at the shared-lib level)."""
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.delete("ratelimit:checkout:testclient")
    yield


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    user_id = user_id or uuid.uuid4()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _make_committed_plan(**overrides) -> Plan:
    defaults = dict(
        slug=f"checkout-api-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR",
        billing_interval=BillingInterval.ONE_TIME,
    )
    defaults.update(overrides)
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(Plan(**defaults))
    await database.dispose()
    return plan


def test_checkout_requires_authentication(client):
    response = client.post("/api/v1/checkout/order", json={"plan_id": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.asyncio
@respx.mock
async def test_one_time_checkout_returns_order(client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_api", "amount": 100, "currency": "INR"}))
    plan = await _make_committed_plan()

    response = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=_auth_header())

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["checkout_type"] == "order"
    assert data["order_id"] == "order_api"
    assert data["amount"] == plan.amount


@pytest.mark.asyncio
async def test_unknown_plan_id_returns_404(client):
    response = client.post("/api/v1/checkout/order", json={"plan_id": str(uuid.uuid4())}, headers=_auth_header())
    assert response.status_code == 404


def test_garbage_plan_id_returns_422(client):
    response = client.post("/api/v1/checkout/order", json={"plan_id": "not-a-uuid"}, headers=_auth_header())
    assert response.status_code == 422


def test_extra_amount_field_is_rejected(client):
    """`CheckoutRequest` uses `extra=\"forbid\"` — a client can't smuggle an
    amount in even if it tries."""
    response = client.post(
        "/api/v1/checkout/order", json={"plan_id": str(uuid.uuid4()), "amount": 1}, headers=_auth_header()
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@respx.mock
async def test_duplicate_idempotency_key_replays_same_order(client):
    order_route = respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_replay"}))
    plan = await _make_committed_plan()
    headers = {**_auth_header(), "Idempotency-Key": str(uuid.uuid4())}

    first = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=headers)
    second = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=headers)

    assert first.json()["data"]["order_id"] == second.json()["data"]["order_id"] == "order_replay"
    assert order_route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_one_time_checkout_returns_local_payment_id(client):
    """Added in Payment Service 2.0 (M1.3) so the frontend has something to
    poll GET /checkout/session/{id} with — before this, only Razorpay's own
    order_id was returned. Persistence of the row itself is already covered
    by test_checkout_service.py; this only checks the API contract."""
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_pid"}))
    plan = await _make_committed_plan()

    response = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=_auth_header())

    payment_id = response.json()["data"]["payment_id"]
    assert payment_id is not None
    uuid.UUID(payment_id)  # a real UUID, not just a truthy value


# ----------------------------------------------------------------------
# Payment Service 2.0.1 — allow_auto_subscription / allow_manual_payment gate
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkout_returns_409_when_manual_payment_disallowed(client):
    plan = await _make_committed_plan(billing_interval=BillingInterval.MONTHLY, allow_manual_payment=False)

    response = client.post(
        "/api/v1/checkout/order", json={"plan_id": str(plan.id), "renewal_mode": "MANUAL"}, headers=_auth_header()
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_checkout_returns_409_when_auto_subscription_disallowed(client):
    plan = await _make_committed_plan(billing_interval=BillingInterval.MONTHLY, allow_auto_subscription=False)

    response = client.post("/api/v1/checkout/order", json={"plan_id": str(plan.id)}, headers=_auth_header())

    assert response.status_code == 409


# ----------------------------------------------------------------------
# POST /checkout/verify
# ----------------------------------------------------------------------


def _order_signature(*, order_id: str, payment_id: str) -> str:
    secret = get_settings().razorpay_key_secret
    message = f"{order_id}|{payment_id}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _subscription_signature(*, payment_id: str, subscription_id: str) -> str:
    secret = get_settings().razorpay_key_secret
    message = f"{payment_id}|{subscription_id}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


async def _make_committed_payment(*, user_id: uuid.UUID, plan_id: uuid.UUID, **overrides) -> Payment:
    defaults = dict(
        user_id=user_id, plan_id=plan_id, amount=100, currency="INR",
        provider_order_id=f"order_{uuid.uuid4().hex[:12]}", status=PaymentStatus.CREATED,
    )
    defaults.update(overrides)
    async with database.session_scope() as session:
        payment = await PaymentRepository(session).create(Payment(**defaults))
    await database.dispose()
    return payment


async def _make_committed_subscription(*, user_id: uuid.UUID, plan_id: uuid.UUID, **overrides) -> Subscription:
    defaults = dict(
        user_id=user_id, plan_id=plan_id,
        provider_subscription_id=f"sub_{uuid.uuid4().hex[:12]}", status=SubscriptionStatus.PENDING,
    )
    defaults.update(overrides)
    async with database.session_scope() as session:
        subscription = await SubscriptionRepository(session).create(Subscription(**defaults))
    await database.dispose()
    return subscription


@pytest.mark.asyncio
async def test_verify_order_with_valid_signature_marks_client_verified():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=user_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/checkout/verify",
            json={
                "razorpay_order_id": payment.provider_order_id,
                "razorpay_payment_id": "pay_valid",
                "razorpay_signature": _order_signature(order_id=payment.provider_order_id, payment_id="pay_valid"),
            },
            headers=_auth_header(user_id),
        )

    assert response.status_code == 200
    assert response.json()["data"]["verified"] is True
    async with database.session_scope() as session:
        refreshed = await PaymentRepository(session).get_by_id(payment.id)
        assert refreshed.client_verified_at is not None
        # verify never activates — status is untouched.
        assert refreshed.status == PaymentStatus.CREATED
    await database.dispose()


@pytest.mark.asyncio
async def test_verify_order_with_invalid_signature_is_rejected_and_writes_nothing():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=user_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/checkout/verify",
            json={
                "razorpay_order_id": payment.provider_order_id,
                "razorpay_payment_id": "pay_valid",
                "razorpay_signature": "0" * 64,
            },
            headers=_auth_header(user_id),
        )

    assert response.status_code == 403
    async with database.session_scope() as session:
        refreshed = await PaymentRepository(session).get_by_id(payment.id)
        assert refreshed.client_verified_at is None
    await database.dispose()


@pytest.mark.asyncio
async def test_verify_subscription_with_valid_signature_marks_client_verified():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan(billing_interval=BillingInterval.MONTHLY)
    subscription = await _make_committed_subscription(user_id=user_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/checkout/verify",
            json={
                "razorpay_subscription_id": subscription.provider_subscription_id,
                "razorpay_payment_id": "pay_sub_valid",
                "razorpay_signature": _subscription_signature(
                    payment_id="pay_sub_valid", subscription_id=subscription.provider_subscription_id
                ),
            },
            headers=_auth_header(user_id),
        )

    assert response.status_code == 200
    async with database.session_scope() as session:
        refreshed = await SubscriptionRepository(session).get_by_id(subscription.id)
        assert refreshed.client_verified_at is not None
        assert refreshed.status == SubscriptionStatus.PENDING
    await database.dispose()


def test_verify_rejects_both_order_and_subscription_id():
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/checkout/verify",
            json={
                "razorpay_order_id": "order_x",
                "razorpay_subscription_id": "sub_x",
                "razorpay_payment_id": "pay_x",
                "razorpay_signature": "abc",
            },
            headers=_auth_header(),
        )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_verify_does_not_leak_another_users_payment():
    owner_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=owner_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/checkout/verify",
            json={
                "razorpay_order_id": payment.provider_order_id,
                "razorpay_payment_id": "pay_valid",
                "razorpay_signature": _order_signature(order_id=payment.provider_order_id, payment_id="pay_valid"),
            },
            headers=_auth_header(other_user_id),
        )

    assert response.status_code == 404


# ----------------------------------------------------------------------
# GET /checkout/session/{id}
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_for_created_payment():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=user_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{payment.id}", headers=_auth_header(user_id))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["state"] == "CREATED"
    assert data["payment"]["id"] == str(payment.id)
    assert data["subscription"] is None
    assert data["retry_allowed"] is False


@pytest.mark.asyncio
async def test_session_for_verified_but_not_yet_captured_payment_is_verifying():
    from sendlo_shared.utils import utcnow

    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=user_id, plan_id=plan.id)
    async with database.session_scope() as session:
        repo = PaymentRepository(session)
        row = await repo.get_by_id(payment.id)
        row.client_verified_at = utcnow()
        await repo.save(row)
    await database.dispose()

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{payment.id}", headers=_auth_header(user_id))

    assert response.json()["data"]["state"] == "VERIFYING"


@pytest.mark.asyncio
async def test_session_for_captured_payment_is_paid():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=user_id, plan_id=plan.id, status=PaymentStatus.CAPTURED)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{payment.id}", headers=_auth_header(user_id))

    assert response.json()["data"]["state"] == "PAID"


@pytest.mark.asyncio
async def test_session_for_failed_payment_reports_failure_reason():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(
        user_id=user_id, plan_id=plan.id, status=PaymentStatus.FAILED, error_description="Card declined"
    )

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{payment.id}", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["state"] == "FAILED"
    assert data["failure_reason"] == "Card declined"
    assert data["retry_allowed"] is True


@pytest.mark.asyncio
async def test_session_for_pending_subscription():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan(name="Gold", billing_interval=BillingInterval.MONTHLY)
    subscription = await _make_committed_subscription(user_id=user_id, plan_id=plan.id, renewal_mode=RenewalMode.AUTO)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{subscription.id}", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["state"] == "PENDING"
    assert data["subscription"]["plan"] == "Gold"
    assert data["subscription"]["renewal_mode"] == "AUTO"
    assert data["payment"] is None


@pytest.mark.asyncio
async def test_session_for_active_subscription_is_paid():
    user_id = uuid.uuid4()
    plan = await _make_committed_plan(billing_interval=BillingInterval.MONTHLY)
    subscription = await _make_committed_subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{subscription.id}", headers=_auth_header(user_id))

    assert response.json()["data"]["state"] == "PAID"


@pytest.mark.asyncio
async def test_session_for_cancelled_subscription_is_not_retryable():
    """No retry mechanism exists for a subscription-backed session (see
    CheckoutSessionService's docstring) — retry_allowed must stay False
    even though the state is a terminal, failure-adjacent one."""
    user_id = uuid.uuid4()
    plan = await _make_committed_plan(billing_interval=BillingInterval.MONTHLY)
    subscription = await _make_committed_subscription(
        user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.CANCELLED
    )

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{subscription.id}", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["state"] == "CANCELLED"
    assert data["retry_allowed"] is False


@pytest.mark.asyncio
async def test_session_not_found_for_unknown_id():
    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{uuid.uuid4()}", headers=_auth_header())
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_session_does_not_leak_another_users_payment():
    owner_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    plan = await _make_committed_plan()
    payment = await _make_committed_payment(user_id=owner_id, plan_id=plan.id)

    with TestClient(app) as client:
        response = client.get(f"/api/v1/checkout/session/{payment.id}", headers=_auth_header(other_user_id))

    assert response.status_code == 404
