"""API-layer tests for `/api/v1/subscription/*`."""

import uuid

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from sendlo_shared.security import create_access_token

BASE_URL = "https://api.razorpay.com/v1"


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _make_committed_subscription(*, status: SubscriptionStatus, **overrides) -> Subscription:
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"sub-api-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
        )
        subscription = await SubscriptionRepository(session).create(
            Subscription(plan_id=plan.id, status=status, **overrides)
        )
    await database.dispose()
    return subscription


async def _make_committed_plan(**overrides) -> Plan:
    defaults = dict(
        slug=f"sub-api-plan-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR",
        billing_interval=BillingInterval.MONTHLY,
    )
    defaults.update(overrides)
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(Plan(**defaults))
    await database.dispose()
    return plan


def test_get_subscription_requires_authentication(client):
    response = client.get("/api/v1/subscription")
    assert response.status_code == 401


def test_get_subscription_returns_404_when_none(client):
    response = client.get("/api/v1/subscription", headers=_auth_header(uuid.uuid4()))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_subscription_returns_current_subscription(client):
    user_id = uuid.uuid4()
    subscription = await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}"
    )

    response = client.get("/api/v1/subscription", headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(subscription.id)


@pytest.mark.asyncio
@respx.mock
async def test_cancel_at_period_end_does_not_call_razorpay(client):
    cancel_route = respx.post(url__regex=rf"{BASE_URL}/subscriptions/.*/cancel").mock(return_value=httpx.Response(200))
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}"
    )

    response = client.post("/api/v1/subscription/cancel", json={"cancel_at_period_end": True}, headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["cancel_at_period_end"] is True
    assert response.json()["data"]["status"] == "ACTIVE"
    assert not cancel_route.called


@pytest.mark.asyncio
@respx.mock
async def test_cancel_immediate_calls_razorpay_and_cancels(client):
    respx.post(url__regex=rf"{BASE_URL}/subscriptions/.*/cancel").mock(return_value=httpx.Response(200, json={"status": "cancelled"}))
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}"
    )

    response = client.post("/api/v1/subscription/cancel", json={"cancel_at_period_end": False}, headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_resume_without_pending_cancellation_returns_409(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}"
    )

    response = client.post("/api/v1/subscription/resume", headers=_auth_header(user_id))
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_resume_clears_pending_cancellation(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
        cancel_at_period_end=True,
    )

    response = client.post("/api/v1/subscription/resume", headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["cancel_at_period_end"] is False


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 5 — POST /subscription/change-plan
# ----------------------------------------------------------------------


def test_change_plan_requires_authentication(client):
    response = client.post("/api/v1/subscription/change-plan", json={"plan_id": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_change_plan_next_cycle_schedules_and_returns_subscription(client):
    user_id = uuid.uuid4()
    subscription = await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, renewal_mode=RenewalMode.MANUAL
    )
    new_plan = await _make_committed_plan(amount=999900)

    response = client.post(
        "/api/v1/subscription/change-plan",
        json={"plan_id": str(new_plan.id), "effective": "next_cycle"},
        headers=_auth_header(user_id),
    )

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["effective"] == "next_cycle"
    assert data["checkout"] is None
    assert data["subscription"]["pending_plan_id"] == str(new_plan.id)


@pytest.mark.asyncio
async def test_change_plan_immediate_downgrade_returns_409(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, renewal_mode=RenewalMode.MANUAL
    )
    cheaper_plan = await _make_committed_plan(amount=1)

    response = client.post(
        "/api/v1/subscription/change-plan",
        json={"plan_id": str(cheaper_plan.id), "effective": "immediate"},
        headers=_auth_header(user_id),
    )
    assert response.status_code == 409


@pytest.mark.asyncio
@respx.mock
async def test_change_plan_immediate_upgrade_returns_checkout(client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_api_upgrade"}))
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, renewal_mode=RenewalMode.MANUAL
    )
    pricier_plan = await _make_committed_plan(amount=999900)

    response = client.post(
        "/api/v1/subscription/change-plan",
        json={"plan_id": str(pricier_plan.id), "effective": "immediate"},
        headers=_auth_header(user_id),
    )

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["effective"] == "immediate"
    assert data["subscription"] is None
    assert data["checkout"]["checkout_type"] == "order"
    assert data["checkout"]["amount"] == 999900


@pytest.mark.asyncio
async def test_get_subscription_exposes_renewal_mode(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, renewal_mode=RenewalMode.MANUAL
    )

    response = client.get("/api/v1/subscription", headers=_auth_header(user_id))

    assert response.json()["data"]["renewal_mode"] == "MANUAL"
    assert response.json()["data"]["grace_until"] is None


def test_manual_renew_requires_authentication(client):
    response = client.post("/api/v1/subscription/manual-renew")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_manual_renew_returns_404_when_no_subscription(client):
    response = client.post("/api/v1/subscription/manual-renew", headers=_auth_header(uuid.uuid4()))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_manual_renew_returns_409_for_auto_subscription(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
    )

    response = client.post("/api/v1/subscription/manual-renew", headers=_auth_header(user_id))
    assert response.status_code == 409


@pytest.mark.asyncio
@respx.mock
async def test_manual_renew_creates_fresh_order(client):
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(200, json={"id": "order_manual_renew"}))
    user_id = uuid.uuid4()
    await _make_committed_subscription(status=SubscriptionStatus.ACTIVE, user_id=user_id, renewal_mode=RenewalMode.MANUAL)

    response = client.post("/api/v1/subscription/manual-renew", headers=_auth_header(user_id))

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["checkout_type"] == "order"
    assert data["order_id"] == "order_manual_renew"
    assert data["payment_id"] is not None
