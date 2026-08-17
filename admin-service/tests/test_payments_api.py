"""API-layer tests for `/api/v1/admin/payments/*` — proxies to
payment-service's real `/api/v1/internal/payments*` over the Docker
network, same pattern as `test_usage_api.py`. `/payments/summary` (Super
Admin Control Plane project, Part J) is new — no recomputation happens in
this service, so these tests only confirm the RBAC gate and that the
passthrough shape is intact.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_list_payments_requires_payments_read_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no payments.read

    response = client.get("/api/v1/admin/payments", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_payments_summary_requires_payments_read_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no payments.read

    response = client.get("/api/v1/admin/payments/summary", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_payments_summary_proxies_the_real_payment_service_response(client):
    _, token = await create_real_admin(roles=["FINANCE"])  # has payments.read

    response = client.get(
        "/api/v1/admin/payments/summary",
        headers=auth_header(token),
        params={"period": "last_30_days"},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["currency"] == "INR"
    assert data["unit"] == "paise"
    assert set(data.keys()) >= {
        "gross_revenue", "refund_amount", "net_revenue", "failed_attempted_amount", "refund_data_complete_since",
    }
