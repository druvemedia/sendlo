"""API-layer tests for `/api/v1/admin/usage/*` — proxies to usage-service's
real `/api/v1/internal/usage/*` over the Docker network (Usage & Limits
Tracking, Phase 10), same pattern as `test_subscriptions_overrides_api.py`.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_get_user_usage_requires_usage_read_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no usage.read

    response = client.get(f"/api/v1/admin/usage/{uuid.uuid4()}", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_platform_usage_requires_usage_read_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/usage/platform", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_user_usage_proxies_the_real_usage_service_response(client):
    _, token = await create_real_admin(roles=["SUPPORT"])  # has usage.read
    user_id = str(uuid.uuid4())

    response = client.get(f"/api/v1/admin/usage/{user_id}", headers=auth_header(token))

    assert response.status_code == 200
    metrics = {m["metric"] for m in response.json()["data"]}
    assert metrics == {"monthly_messages", "monthly_dm", "monthly_comments", "automation_runs"}


@pytest.mark.asyncio
async def test_get_platform_usage_proxies_the_real_usage_service_response(client):
    _, token = await create_real_admin(roles=["FINANCE"])  # has usage.read

    response = client.get("/api/v1/admin/usage/platform", headers=auth_header(token))

    assert response.status_code == 200
    metrics = {m["metric"] for m in response.json()["data"]}
    assert metrics == {"monthly_messages", "monthly_dm", "monthly_comments", "automation_runs"}


@pytest.mark.asyncio
async def test_get_platform_usage_history_requires_usage_read_permission(client):
    """Super Admin Control Plane project, Part J."""
    _, token = await create_real_admin(roles=["ANALYST"])  # no usage.read

    response = client.get("/api/v1/admin/usage/platform/history", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_platform_usage_history_proxies_the_real_usage_service_response(client):
    _, token = await create_real_admin(roles=["OPERATIONS"])  # has usage.read

    response = client.get(
        "/api/v1/admin/usage/platform/history",
        headers=auth_header(token),
        params={"period": "last_7_days"},
    )

    assert response.status_code == 200
    assert isinstance(response.json()["data"], list)
