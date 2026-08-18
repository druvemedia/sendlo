"""API-layer tests for `/api/v1/internal/subscriptions` — admin-scoped,
read-only, all-users listing consumed only by admin-service, PLUS (Gate 6
of the Notification Platform project) `/subscriptions/expiring-soon`,
consumed directly by notification-service's scheduled poller under the
plain `get_service_caller` credential (no admin-identity headers)."""

import uuid
from datetime import timedelta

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
from sendlo_shared.utils import utcnow

settings = get_settings()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-test",
    }


def _service_headers() -> dict[str, str]:
    """No `X-Admin-Service-Identity`/`X-Admin-User-ID` — `get_service_
    caller` is a plain shared-credential check, not the admin-identity one
    (see `build_service_auth_dependency`'s docstring)."""
    return {"Authorization": f"Bearer {settings.admin_service_credential}"}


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


def test_subscriptions_summary_requires_service_credential(client):
    response = client.get("/api/v1/internal/subscriptions/summary")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_subscriptions_summary_counts_by_status():
    """Table-wide, no date scope possible — asserts by delta against the
    shared dev DB, same convention as the repository-level test. A fresh
    `TestClient` is opened separately before and after the async DB work
    (rather than reusing one `client` fixture across the async gap, which
    hits an asyncpg/event-loop conflict — see
    `test_get_platform_usage_aggregates_across_users` in usage-service for
    the same established pattern)."""
    with TestClient(app) as c:
        before = c.get("/api/v1/internal/subscriptions/summary", headers=_admin_headers()).json()["data"]

    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"sum-sub-plan-{uuid.uuid4().hex[:8]}", name="Summary Sub Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.MONTHLY,
            )
        )
        repo = SubscriptionRepository(session)
        await repo.create(Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE))
        await repo.create(Subscription(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE))
    await database.dispose()

    with TestClient(app) as c:
        after = c.get("/api/v1/internal/subscriptions/summary", headers=_admin_headers()).json()["data"]
    assert after["by_status"]["ACTIVE"] - before["by_status"]["ACTIVE"] == 1
    assert after["by_status"]["PAST_DUE"] - before["by_status"]["PAST_DUE"] == 1
    assert set(after["by_status"].keys()) == {"PENDING", "TRIAL", "ACTIVE", "PAST_DUE", "CANCELLED", "EXPIRED"}
    assert after["total"] == sum(after["by_status"].values())


def test_expiring_soon_requires_service_credential(client):
    response = client.get("/api/v1/internal/subscriptions/expiring-soon")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_expiring_soon_returns_matches_within_the_window_and_excludes_others():
    now = utcnow()
    async with database.session_scope() as session:
        plan = await PlanRepository(session).create(
            Plan(
                slug=f"exp-soon-plan-{uuid.uuid4().hex[:8]}", name="Expiring Soon Plan", amount=100, currency="INR",
                billing_interval=BillingInterval.MONTHLY,
            )
        )
        repo = SubscriptionRepository(session)
        inside = await repo.create(
            Subscription(
                user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
                current_period_end=now + timedelta(days=1),
            )
        )
        outside = await repo.create(
            Subscription(
                user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
                current_period_end=now + timedelta(days=30),
            )
        )
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            "/api/v1/internal/subscriptions/expiring-soon", headers=_service_headers(),
            params={"within_days": 3},
        )
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert str(inside.id) in ids
    assert str(outside.id) not in ids
