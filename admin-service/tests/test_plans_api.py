"""API-layer tests for `/api/v1/admin/plans` — proxies to payment-service's
real `/api/v1/internal/plans` over the Docker network."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_list_plans_requires_plans_read_permission(client):
    _, token = await create_real_admin(roles=["OPERATIONS"])  # no plans.read

    response = client.get("/api/v1/admin/plans", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_plans_succeeds_for_finance(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get("/api/v1/admin/plans", headers=auth_header(token))

    assert response.status_code == 200
    assert isinstance(response.json()["data"], list)


@pytest.mark.asyncio
async def test_analyst_cannot_write_plans(client):
    """ANALYST has `plans.read` implicitly? No — ANALYST only has
    dashboard.read/users.read (see the seeded mapping), so this asserts
    plans.write is refused for a role that was never granted it."""
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={"slug": "should-not-be-created", "name": "Blocked", "amount": 100, "billing_interval": "MONTHLY"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_and_update_a_plan(client):
    import uuid

    _, token = await create_real_admin(roles=["ADMIN"])
    slug = f"admin-api-{uuid.uuid4().hex[:8]}"

    create_response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={"slug": slug, "name": "Admin API Plan", "amount": 100, "billing_interval": "MONTHLY"},
    )
    assert create_response.status_code == 200
    plan_id = create_response.json()["data"]["id"]

    update_response = client.patch(
        f"/api/v1/admin/plans/{plan_id}", headers=auth_header(token), json={"amount": 250}
    )
    assert update_response.status_code == 200
    assert update_response.json()["data"]["amount"] == 250
