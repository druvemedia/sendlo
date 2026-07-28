"""API-layer tests for `POST /api/v1/checkout/order`."""

import uuid

import httpx
import pytest
import redis as sync_redis
import respx
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository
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
