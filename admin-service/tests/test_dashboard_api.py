"""API-layer tests for `/api/v1/admin/dashboard/*` — proxies to
analytics-service's real `/api/v1/platform-analytics/*` over the Docker
network. admin-service adds only RBAC in front; the response shape/values
are analytics-service's own responsibility (already tested in that
service's own suite) — this just confirms the passthrough and the
permission gate work."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_overview_requires_authentication(client):
    response = client.get("/api/v1/admin/dashboard/overview")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_overview_requires_dashboard_read_permission(client):
    _, token = await create_real_admin(roles=[])  # no roles at all

    response = client.get("/api/v1/admin/dashboard/overview", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_overview_succeeds_for_any_role_with_dashboard_read(client):
    _, token = await create_real_admin(roles=["SUPPORT"])

    response = client.get(
        "/api/v1/admin/dashboard/overview", headers=auth_header(token), params={"period": "last_7_days"}
    )

    assert response.status_code == 200
    assert response.json()["success"] is True


@pytest.mark.asyncio
async def test_revenue_endpoint_proxies_through(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get(
        "/api/v1/admin/dashboard/revenue", headers=auth_header(token), params={"period": "last_30_days"}
    )

    assert response.status_code == 200
    assert "mrr" in response.json()["data"]
