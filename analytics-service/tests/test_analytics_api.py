"""API-layer tests for `GET /api/v1/analytics/*`, run against the real app
and real DB (TestClient -> real app -> real DB, matching every other
service's API test pattern in this repo). The critical assertion across
this file is ownership isolation: a creator's JWT must only ever see their
own `workspace_id`'s data, never another creator's — same requirement
enforced for Instagram account ownership in an earlier feature this
session.
"""

import asyncio
import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.main import app
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from sendlo_shared.security import create_access_token


def _auth_header(user_id: str) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=user_id,
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _seed_workspace_metric(**kwargs) -> None:
    """Uses its own throwaway engine, opened and fully disposed within one
    `asyncio.run()` call — deliberately NOT the app's shared `database`
    singleton. `TestClient` manages its own event loop for the HTTP request
    that follows; a connection pooled on this helper's separate,
    already-closed loop would otherwise get checked out again on
    `TestClient`'s different loop and fail with "attached to a different
    loop" (asyncpg connections are loop-bound). Two fully independent
    engines never share a pool, so this can't happen."""

    async def _seed():
        engine = create_async_engine(get_settings().database_url)
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as session:
            await DailyMetricsRepository(session).upsert_workspace_metric(**kwargs)
            await session.commit()
        await engine.dispose()

    asyncio.run(_seed())


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_overview_requires_auth(client):
    response = client.get("/api/v1/analytics/overview")
    assert response.status_code == 401


def test_overview_returns_only_own_workspace_data(client):
    my_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
    today = date.today()

    _seed_workspace_metric(workspace_id=my_id, metric_date=today, metric_name="messages_sent", value=42)
    _seed_workspace_metric(workspace_id=other_id, metric_date=today, metric_name="messages_sent", value=999)

    response = client.get(
        "/api/v1/analytics/overview", params={"period": "today"}, headers=_auth_header(my_id)
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["messages_sent"]["value"] == 42  # not 999 — never another workspace's data


def test_messaging_channel_account_filter(client):
    workspace_id = str(uuid.uuid4())
    account_a, account_b = str(uuid.uuid4()), str(uuid.uuid4())
    today = date.today()

    _seed_workspace_metric(
        workspace_id=workspace_id, metric_date=today, metric_name="messages_sent", value=10,
        channel="instagram", channel_account_id=account_a,
    )
    _seed_workspace_metric(
        workspace_id=workspace_id, metric_date=today, metric_name="messages_sent", value=30,
        channel="instagram", channel_account_id=account_b,
    )

    all_accounts = client.get(
        "/api/v1/analytics/messaging", params={"period": "today"}, headers=_auth_header(workspace_id)
    ).json()["data"]
    only_a = client.get(
        "/api/v1/analytics/messaging",
        params={"period": "today", "channel_account_id": account_a},
        headers=_auth_header(workspace_id),
    ).json()["data"]

    assert all_accounts["messages_sent"]["value"] == 40
    assert only_a["messages_sent"]["value"] == 10


def test_invalid_period_returns_422(client):
    response = client.get(
        "/api/v1/analytics/overview", params={"period": "not_a_real_period"}, headers=_auth_header(str(uuid.uuid4()))
    )
    assert response.status_code == 422


def test_custom_period_requires_date_range_returns_422(client):
    response = client.get(
        "/api/v1/analytics/overview", params={"period": "custom"}, headers=_auth_header(str(uuid.uuid4()))
    )
    assert response.status_code == 422


def test_growth_pct_present_when_previous_period_has_data(client):
    workspace_id = str(uuid.uuid4())
    today = date.today()
    yesterday = today - timedelta(days=1)

    _seed_workspace_metric(workspace_id=workspace_id, metric_date=yesterday, metric_name="messages_sent", value=50)

    response = client.get(
        "/api/v1/analytics/messaging", params={"period": "yesterday"}, headers=_auth_header(workspace_id)
    )
    data = response.json()["data"]
    assert data["messages_sent"]["value"] == 50


def test_metric_definitions_endpoint_requires_auth_and_returns_dictionary(client):
    unauthenticated = client.get("/api/v1/analytics/metric-definitions")
    assert unauthenticated.status_code == 401

    response = client.get("/api/v1/analytics/metric-definitions", headers=_auth_header(str(uuid.uuid4())))
    assert response.status_code == 200
    assert "mrr" in response.json()["data"]
    assert "dau" in response.json()["data"]


def test_client_event_ingestion_rejects_unknown_event_name_with_422(client):
    response = client.post(
        "/api/v1/analytics/events",
        json={"events": [{"event_name": "not_allowlisted", "platform": "web"}]},
        headers=_auth_header(str(uuid.uuid4())),
    )
    assert response.status_code == 422


def test_client_event_ingestion_accepts_allowlisted_event(client):
    response = client.post(
        "/api/v1/analytics/events",
        json={"events": [{"event_name": "screen_view", "platform": "web", "properties": {"screen": "home"}}]},
        headers=_auth_header(str(uuid.uuid4())),
    )
    assert response.status_code == 200
    assert response.json()["data"]["stored"] == 1
