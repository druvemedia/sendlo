"""API-layer tests for `/api/v1/internal/subscriptions` — admin-scoped,
read-only, all-users listing consumed only by admin-service."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import BillingInterval, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository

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


def test_list_subscriptions_requires_service_credential(client):
    response = client.get("/api/v1/internal/subscriptions")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_subscriptions_includes_user_id_and_supports_status_filter(client):
    user_id = uuid.uuid4()
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"sub-plan-{uuid.uuid4().hex[:8]}", name="Sub Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.MONTHLY,
            )
        )
        subscription = await SubscriptionRepository(session).create(
            Subscription(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE)
        )
    await database.dispose()

    response = client.get(
        "/api/v1/internal/subscriptions", headers=_admin_headers(), params={"status": "ACTIVE", "page_size": 100}
    )
    assert response.status_code == 200
    items = response.json()["data"]
    match = next(item for item in items if item["id"] == str(subscription.id))
    assert match["user_id"] == str(user_id)
    assert match["status"] == "ACTIVE"
