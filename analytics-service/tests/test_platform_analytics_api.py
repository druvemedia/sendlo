"""API-layer tests for `GET /api/v1/platform-analytics/*`.

No JWT is required or asserted here — see
`app/api/v1/platform_analytics.py`'s module docstring: this service
intentionally has no admin authorization layer of its own, the only gate
is that these routes are excluded from Nginx's public ingress (verified
separately by inspecting `infra/nginx/conf.d/sendlo.conf`, not testable
from inside this service's own test suite).

Each test uses its own randomized date (`_random_day`) since
`daily_platform_metrics` aggregates across ALL workspaces for a given date
— two tests seeding the same date's `mrr` would silently overwrite each
other's value (upsert semantics), not add to it.
"""

import asyncio
import random
import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.main import app
from app.repositories.daily_metrics_repository import DailyMetricsRepository


def _random_day() -> date:
    return date(2021, 1, 1) + timedelta(days=random.randint(0, 3650))


def _seed_platform_metric(**kwargs) -> None:
    """Own throwaway engine, not the app's shared `database` singleton —
    see `test_analytics_api.py`'s `_seed_workspace_metric` docstring for
    why (avoids a cross-event-loop pool collision with `TestClient`)."""

    async def _seed():
        engine = create_async_engine(get_settings().database_url)
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as session:
            await DailyMetricsRepository(session).upsert_platform_metric(**kwargs)
            await session.commit()
        await engine.dispose()

    asyncio.run(_seed())


def _seed_active_entity(**kwargs) -> None:
    async def _seed():
        engine = create_async_engine(get_settings().database_url)
        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as session:
            await DailyMetricsRepository(session).upsert_active_entity(**kwargs)
            await session.commit()
        await engine.dispose()

    asyncio.run(_seed())


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_revenue_endpoint_no_auth_required(client):
    day = _random_day()
    _seed_platform_metric(metric_date=day, metric_name="mrr", value=250000)
    _seed_platform_metric(metric_date=day, metric_name="arr", value=3000000)
    _seed_platform_metric(metric_date=day, metric_name="paid_subscribers", value=25)

    response = client.get(
        "/api/v1/platform-analytics/revenue",
        params={"period": "custom", "date_from": day.isoformat(), "date_to": day.isoformat()},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["mrr"]["value"] == 250000
    assert data["arr"]["value"] == 3000000


def test_users_endpoint_dau_wau_mau(client):
    day = _random_day()
    ws_a, ws_b = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_active_entity(activity_date=day, workspace_id=ws_a, activity_type="user.logged_in")
    _seed_active_entity(activity_date=day, workspace_id=ws_b, activity_type="user.logged_in")
    _seed_active_entity(activity_date=day, workspace_id=ws_a, activity_type="dm.sent")  # same workspace, different activity_type

    response = client.get(
        "/api/v1/platform-analytics/users",
        params={"period": "custom", "date_from": day.isoformat(), "date_to": day.isoformat()},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["dau"] == 2  # distinct workspaces, not distinct (workspace, activity_type) rows


def test_channels_endpoint_breaks_down_by_channel(client):
    day = _random_day()
    _seed_platform_metric(metric_date=day, metric_name="messages_sent", value=100, channel="instagram")

    response = client.get(
        "/api/v1/platform-analytics/channels",
        params={"period": "custom", "date_from": day.isoformat(), "date_to": day.isoformat()},
    )

    assert response.status_code == 200
    channels = response.json()["data"]["channels"]
    instagram = next(c for c in channels if c["channel"] == "instagram")
    assert instagram["messages_sent"] == 100


def test_metric_definitions_no_auth_required(client):
    response = client.get("/api/v1/platform-analytics/metric-definitions")
    assert response.status_code == 200
    assert "mrr" in response.json()["data"]
