"""API-layer tests for `/api/v1/internal/usage/*` — admin-scoped, consumed
only by admin-service (Usage & Limits Tracking, Phase 10). Same
credential-header pattern as payment-service's `test_internal_subscription_api.py`.
"""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.usage_ledger import UsageLedger
from app.models.usage_period import UsagePeriod
from app.repositories.usage_period_repository import UsagePeriodRepository
from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import current_usage_period

settings = get_settings()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-test",
    }


def _service_headers() -> dict[str, str]:
    """No admin-identity headers — `get_service_caller` (Gate 6) is a
    plain shared-credential check, unlike `get_admin_service_caller`."""
    return {"Authorization": f"Bearer {settings.admin_service_credential}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_get_user_usage_requires_service_credential(client):
    response = client.get(f"/api/v1/internal/usage/{uuid.uuid4()}")
    assert response.status_code == 401


def test_get_platform_usage_requires_service_credential(client):
    response = client.get("/api/v1/internal/usage/platform")
    assert response.status_code == 401


def test_get_platform_usage_history_requires_service_credential(client):
    response = client.get("/api/v1/internal/usage/platform/history")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_platform_usage_history_returns_the_recorded_day():
    """This route commits real rows to the shared dev DB via
    `database.session_scope()` — repeated test runs against the same fixed
    day would accumulate under an exact-value assertion, so this asserts by
    delta (before/after), same convention as payment-service's summary API
    tests. A fresh `TestClient` is opened separately before/after the async
    DB work (mixing one `TestClient` instance across an async gap hits an
    asyncpg/event-loop conflict)."""
    day = "2020-05-25"
    at = datetime(2020, 5, 25, 8, 0, 0, tzinfo=timezone.utc)
    user_id = uuid.uuid4()
    params = {"period": "custom", "date_from": day, "date_to": day}

    with TestClient(app) as client:
        before_points = client.get(
            "/api/v1/internal/usage/platform/history", headers=_admin_headers(), params=params
        ).json()["data"]
    used_before = next((p["used"] for p in before_points if p["metric"] == "monthly_comments"), 0)

    async with database.session_scope() as session:
        period = await UsagePeriodRepository(session).create(
            UsagePeriod(user_id=user_id, period_start=at, period_end=at, is_current=False)
        )
        session.add(
            UsageLedger(
                event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric="monthly_comments",
                quantity=6, occurred_at=at, source_event_name="public_reply.sent",
            )
        )
    await database.dispose()

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/internal/usage/platform/history", headers=_admin_headers(), params=params
        )

    assert response.status_code == 200
    points = response.json()["data"]
    match = next(p for p in points if p["metric"] == "monthly_comments")
    assert match["day"] == day
    assert match["used"] - used_before == 6


def test_get_user_usage_returns_the_same_shape_as_the_creator_route(client):
    user_id = uuid.uuid4()

    response = client.get(f"/api/v1/internal/usage/{user_id}", headers=_admin_headers())

    assert response.status_code == 200
    metrics = {m["metric"] for m in response.json()["data"]}
    assert metrics == {"monthly_messages", "monthly_dm", "monthly_comments", "automation_runs"}


@pytest.mark.asyncio
async def test_get_platform_usage_aggregates_across_users():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    period_start, period_end = current_usage_period()
    async with database.session_scope() as session:
        repo = UsagePeriodRepository(session)
        period_a = await repo.create(
            UsagePeriod(user_id=user_a, period_start=period_start, period_end=period_end, is_current=True)
        )
        period_b = await repo.create(
            UsagePeriod(user_id=user_b, period_start=period_start, period_end=period_end, is_current=True)
        )
        session.add_all([
            UsageLedger(
                event_id=str(uuid.uuid4()), user_id=user_a, usage_period_id=period_a.id, metric="automation_runs",
                quantity=2, occurred_at=datetime.now(timezone.utc), source_event_name="automation.matched",
            ),
            UsageLedger(
                event_id=str(uuid.uuid4()), user_id=user_b, usage_period_id=period_b.id, metric="automation_runs",
                quantity=5, occurred_at=datetime.now(timezone.utc), source_event_name="automation.matched",
            ),
        ])
    await database.dispose()

    with TestClient(app) as client:
        response = client.get("/api/v1/internal/usage/platform", headers=_admin_headers())

    assert response.status_code == 200
    runs = next(m for m in response.json()["data"] if m["metric"] == "automation_runs")
    assert runs["used"] >= 7  # at least these two - other tests may add more to the same shared DB


def test_threshold_check_requires_service_credential(client):
    response = client.get("/api/v1/internal/usage/threshold-check")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_threshold_check_returns_a_user_past_the_threshold():
    """Notification Platform project, Gate 6 — the scheduled poller's
    actual source query, exercised end to end through the real HTTP route
    (not just the service method directly)."""
    user_id = uuid.uuid4()
    period_start, period_end = current_usage_period()
    redis_client = RedisClient(settings.redis_url)
    await redis_client.set_json(
        entitlement_cache_key(str(user_id)),
        EntitlementCacheEntry(subscription_active=True, limits={"monthly_dm": 100}).model_dump(mode="json"),
    )
    async with database.session_scope() as session:
        period = await UsagePeriodRepository(session).create(
            UsagePeriod(user_id=user_id, period_start=period_start, period_end=period_end, is_current=True)
        )
        session.add(
            UsageLedger(
                event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
                quantity=90, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
            )
        )
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            "/api/v1/internal/usage/threshold-check", headers=_service_headers(),
            params={"threshold_percent": 80.0},
        )

    assert response.status_code == 200
    hits = response.json()["data"]
    hit = next(h for h in hits if h["user_id"] == str(user_id) and h["metric"] == "monthly_dm")
    assert hit["used"] == 90
    assert hit["limit"] == 100

    await redis_client.delete(entitlement_cache_key(str(user_id)))
    await redis_client.close()
