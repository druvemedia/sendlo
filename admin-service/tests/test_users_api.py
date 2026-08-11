"""API-layer tests for `/api/v1/admin/users` — proxies to auth-service's
real `/api/v1/internal/users` over the Docker network (this suite is
inherently an integration test, same as every other service's test suite
in this repo relying on real Postgres/Redis/RabbitMQ rather than mocks)."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_users_requires_authentication(client):
    response = client.get("/api/v1/admin/users")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_users_requires_users_read_permission(client):
    _, token = await create_real_admin(roles=["FINANCE"])  # no users.read

    response = client.get("/api/v1/admin/users", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_users_succeeds_for_analyst(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/users", headers=auth_header(token))

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["data"], list)
    assert body["metadata"]["page"] == 1
