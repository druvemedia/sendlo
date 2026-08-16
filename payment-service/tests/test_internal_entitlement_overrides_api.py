"""API-layer tests for `/api/v1/internal/users/{user_id}/entitlement-overrides`
(primary, user-keyed) and the deprecated `/api/v1/internal/subscriptions/{id}/
entitlement-overrides` compatibility alias — Admin Control Plane project.
See `app/api/v1/internal_subscription_overrides.py`'s module docstring.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval
from app.models.plan import Plan
from app.repositories.plan_repository import PlanRepository

settings = get_settings()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-test",
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_get_override_requires_service_credential(client):
    response = client.get(f"/api/v1/internal/users/{uuid.uuid4()}/entitlement-overrides")
    assert response.status_code == 401


def test_get_override_returns_null_when_none_set(client):
    response = client.get(f"/api/v1/internal/users/{uuid.uuid4()}/entitlement-overrides", headers=_admin_headers())
    assert response.status_code == 200
    assert response.json()["data"] is None


def test_set_get_delete_override_round_trip_for_a_user_with_no_subscription(client):
    """The L4 fix, at the API layer: a user with no `Subscription` row at
    all is a fully valid override target — no 404, no subscription
    required first."""
    user_id = uuid.uuid4()

    set_response = client.put(
        f"/api/v1/internal/users/{user_id}/entitlement-overrides",
        headers=_admin_headers(),
        json={"limits_override": {"accounts": 10}, "features_override": {"workflow": {"follow_gate": True}}, "note": "grant"},
    )
    assert set_response.status_code == 200
    data = set_response.json()["data"]
    assert data["user_id"] == str(user_id)
    assert data["subscription_id"] is None

    get_response = client.get(f"/api/v1/internal/users/{user_id}/entitlement-overrides", headers=_admin_headers())
    assert get_response.json()["data"]["limits_override"] == {"accounts": 10}

    delete_response = client.delete(f"/api/v1/internal/users/{user_id}/entitlement-overrides", headers=_admin_headers())
    assert delete_response.status_code == 200
    assert delete_response.json()["data"]["deleted"] is True

    after_delete = client.get(f"/api/v1/internal/users/{user_id}/entitlement-overrides", headers=_admin_headers())
    assert after_delete.json()["data"] is None


def test_set_override_rejects_unknown_feature_key(client):
    user_id = uuid.uuid4()
    response = client.put(
        f"/api/v1/internal/users/{user_id}/entitlement-overrides",
        headers=_admin_headers(),
        json={"limits_override": {}, "features_override": {"nonexistent": {"key": True}}, "note": None},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_deprecated_subscription_keyed_route_resolves_to_same_user(client):
    """Backward-compatibility alias: the subscription-keyed route must
    resolve to and agree with the user-keyed one — same override, same
    data, just addressed differently during the deprecation window."""
    from app.models.enums import RenewalMode, SubscriptionStatus
    from app.models.subscription import Subscription
    from app.repositories.subscription_repository import SubscriptionRepository

    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(slug=f"compat-{uuid.uuid4().hex[:8]}", name="Compat", amount=100, currency="INR", billing_interval=BillingInterval.MONTHLY)
        )
        subscription = await SubscriptionRepository(session).create(
            Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
        )
    await database.dispose()

    set_via_subscription = client.put(
        f"/api/v1/internal/subscriptions/{subscription.id}/entitlement-overrides",
        headers=_admin_headers(),
        json={"limits_override": {"accounts": 3}, "features_override": {}, "note": None},
    )
    assert set_via_subscription.status_code == 200

    get_via_user = client.get(f"/api/v1/internal/users/{user_id}/entitlement-overrides", headers=_admin_headers())
    assert get_via_user.json()["data"]["limits_override"] == {"accounts": 3}

    get_via_subscription = client.get(
        f"/api/v1/internal/subscriptions/{subscription.id}/entitlement-overrides", headers=_admin_headers()
    )
    assert get_via_subscription.json()["data"]["limits_override"] == {"accounts": 3}


def test_deprecated_subscription_keyed_route_404s_for_unknown_subscription(client):
    response = client.get(f"/api/v1/internal/subscriptions/{uuid.uuid4()}/entitlement-overrides", headers=_admin_headers())
    assert response.status_code == 404
