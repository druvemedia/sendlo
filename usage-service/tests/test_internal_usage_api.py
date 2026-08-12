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
from sendlo_shared.usage import current_usage_period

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


def test_get_user_usage_requires_service_credential(client):
    response = client.get(f"/api/v1/internal/usage/{uuid.uuid4()}")
    assert response.status_code == 401


def test_get_platform_usage_requires_service_credential(client):
    response = client.get("/api/v1/internal/usage/platform")
    assert response.status_code == 401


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
