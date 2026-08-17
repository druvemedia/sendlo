"""API-layer tests for `GET /api/v1/billing/status`, `GET /api/v1/plans/current`
(Payment Service 2.0, Phase 3), and `GET /api/v1/billing/health` (post-Phase-5
addendum)."""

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


async def _make_committed_subscription(*, status: SubscriptionStatus, **overrides) -> Subscription:
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"billing-api-{uuid.uuid4().hex[:8]}", name="Gold", amount=29900, currency="INR",
                billing_interval=BillingInterval.MONTHLY,
                limits={"connected_accounts": 3, "automations": 50},
                features={"interactive_buttons": True},
            )
        )
        subscription = await SubscriptionRepository(session).create(Subscription(plan_id=plan.id, status=status, **overrides))
    await database.dispose()
    return subscription


# ----------------------------------------------------------------------
# GET /billing/status
# ----------------------------------------------------------------------


def test_billing_status_requires_authentication(client):
    response = client.get("/api/v1/billing/status")
    assert response.status_code == 401


def test_billing_status_for_free_user_never_404s(client):
    response = client.get("/api/v1/billing/status", headers=_auth_header())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["subscription_status"] == "NONE"
    assert data["plan"] is None
    assert data["renewal_mode"] is None
    assert data["payment_pending"] is False


@pytest.mark.asyncio
async def test_billing_status_for_auto_subscription(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
    )

    response = client.get("/api/v1/billing/status", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["subscription_status"] == "ACTIVE"
    assert data["renewal_mode"] == "AUTO"
    assert data["payment_pending"] is False
    assert data["plan"]["name"] == "Gold"
    assert data["plan"]["amount"] == 29900


@pytest.mark.asyncio
async def test_billing_status_for_pending_manual_subscription_shows_payment_pending(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(status=SubscriptionStatus.PENDING, user_id=user_id, renewal_mode=RenewalMode.MANUAL)

    response = client.get("/api/v1/billing/status", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["subscription_status"] == "PENDING"
    assert data["renewal_mode"] == "MANUAL"
    assert data["payment_pending"] is True


# ----------------------------------------------------------------------
# GET /plans/current
# ----------------------------------------------------------------------


def test_plans_current_requires_authentication(client):
    response = client.get("/api/v1/plans/current")
    assert response.status_code == 401


def test_plans_current_for_free_user_returns_free_tier_defaults(client):
    settings = get_settings()

    response = client.get("/api/v1/plans/current", headers=_auth_header())

    assert response.status_code == 200
    data = response.json()["data"]
    # Super Admin Control Plane project (Free Plan §6c): `plan` is now the
    # canonical Free `Plan` row (a real object), not a bare "Free" string —
    # seeded verbatim from these same settings constants (see
    # alembic/versions/f1a9d3c7e264_free_plan_row.py), so limits/features
    # still match exactly; only the `plan` field's shape changed. One
    # deliberate delta: the seeded row also carries an explicit
    # `workflow.follow_gate: false` (absent from this hardcoded settings
    # constant, where it was always an implicit `.get(..., False)`
    # default) — made visible/editable via the Admin Panel, same
    # enforced value either way.
    assert data["plan"]["slug"] == "free"
    assert data["plan"]["name"] == "Free"
    assert data["limits"] == settings.free_tier_limits
    expected_features = {
        **settings.free_tier_features,
        "workflow": {**settings.free_tier_features["workflow"], "follow_gate": False},
    }
    assert data["features"] == expected_features


@pytest.mark.asyncio
async def test_plans_current_for_subscribed_user_returns_real_plan_limits(client):
    user_id = uuid.uuid4()
    await _make_committed_subscription(
        status=SubscriptionStatus.ACTIVE, user_id=user_id, provider_subscription_id=f"sub_{uuid.uuid4().hex[:8]}",
    )

    response = client.get("/api/v1/plans/current", headers=_auth_header(user_id))

    data = response.json()["data"]
    assert data["plan"]["name"] == "Gold"
    assert data["limits"] == {"connected_accounts": 3, "automations": 50}
    assert data["features"] == {"interactive_buttons": True}


# ----------------------------------------------------------------------
# GET /billing/health (post-Phase-5 addendum, unauthenticated)
# ----------------------------------------------------------------------


@respx.mock
def test_billing_health_requires_no_authentication(client):
    respx.get(f"{BASE_URL}/payments").mock(return_value=httpx.Response(200, json={"items": []}))

    response = client.get("/api/v1/billing/health")

    assert response.status_code == 200
    data = response.json()["data"]
    assert "outbox_worker_status" in data
    assert "subscription_worker_status" in data
    assert "failed_webhook_events" in data
    assert "razorpay_reachable" in data
