"""API-layer tests for `/api/v1/admin/audit-logs` — read-only view of
admin-service's own audit trail. Every mutating action taken in
`test_admins_api.py`/`test_plans_api.py` already writes real rows here, so
this just confirms `audit_logs.read` is enforced and the listing works."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_list_audit_logs_requires_permission(client):
    _, token = await create_real_admin(roles=["OPERATIONS"])  # no audit_logs.read

    response = client.get("/api/v1/admin/audit-logs", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_audit_logs_succeeds_for_admin_role(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])

    response = client.get("/api/v1/admin/audit-logs", headers=auth_header(token), params={"page_size": 5})

    assert response.status_code == 200
    assert isinstance(response.json()["data"], list)
    assert response.json()["metadata"]["total"] >= 0
