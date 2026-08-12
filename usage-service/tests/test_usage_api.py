"""API-layer tests for `/api/v1/usage/*` — creator-facing, JWT-authenticated
(Usage & Limits Tracking, Phase 9). JWTs are minted directly with
`sendlo_shared.security` using usage-service's own configured secret/
issuer/audience, same pattern as automation-service's `test_automation_api.py`.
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
from sendlo_shared.security import create_access_token
from sendlo_shared.usage import current_usage_period


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_get_usage_summary_requires_authentication(client):
    response = client.get("/api/v1/usage")
    assert response.status_code == 401


def test_get_usage_summary_returns_all_usage_metrics_for_a_new_user(client):
    user_id = uuid.uuid4()

    response = client.get("/api/v1/usage", headers=_auth_header(user_id))

    assert response.status_code == 200
    metrics = {m["metric"] for m in response.json()["data"]}
    assert metrics == {"monthly_messages", "monthly_dm", "monthly_comments", "automation_runs"}
    assert all(m["used"] == 0 for m in response.json()["data"])


@pytest.mark.asyncio
async def test_get_usage_metric_reflects_real_ledger_rows():
    user_id = uuid.uuid4()
    period_start, period_end = current_usage_period()
    async with database.session_scope() as session:
        period = await UsagePeriodRepository(session).create(
            UsagePeriod(user_id=user_id, period_start=period_start, period_end=period_end, is_current=True)
        )
        session.add(
            UsageLedger(
                event_id=str(uuid.uuid4()), user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
                quantity=4, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
            )
        )
    await database.dispose()

    with TestClient(app) as client:
        response = client.get("/api/v1/usage/monthly_dm", headers=_auth_header(user_id))

    assert response.status_code == 200
    assert response.json()["data"]["used"] == 4


def test_get_usage_metric_rejects_unknown_metric(client):
    user_id = uuid.uuid4()

    response = client.get("/api/v1/usage/not_a_real_metric", headers=_auth_header(user_id))

    assert response.status_code == 404


def test_get_usage_metric_rejects_a_resource_type_metric(client):
    """`accounts` is Phase 5's resource-count metric - no period/ledger
    concept, so this route (period/ledger-backed) must 404 it too."""
    user_id = uuid.uuid4()

    response = client.get("/api/v1/usage/accounts", headers=_auth_header(user_id))

    assert response.status_code == 404


def test_a_users_usage_is_isolated_from_another_users(client):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()

    response_a = client.get("/api/v1/usage/monthly_dm", headers=_auth_header(user_a))
    response_b = client.get("/api/v1/usage/monthly_dm", headers=_auth_header(user_b))

    assert response_a.json()["data"]["used"] == 0
    assert response_b.json()["data"]["used"] == 0
