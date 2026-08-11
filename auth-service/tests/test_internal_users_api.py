"""API-layer tests for `/api/v1/internal/users` — admin-scoped, read-only
user listing consumed only by admin-service. Authenticated with the shared
`ADMIN_SERVICE_CREDENTIAL`, not a creator JWT — see
`app/api/v1/internal_users.py`'s module docstring.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.user_repository import UserRepository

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


def test_list_users_requires_service_credential(client):
    response = client.get("/api/v1/internal/users")
    assert response.status_code == 401


def test_list_users_rejects_creator_style_missing_identity_header(client):
    response = client.get(
        "/api/v1/internal/users",
        headers={"Authorization": f"Bearer {settings.admin_service_credential}", "X-Admin-User-ID": "admin-test"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_users_search_matches_by_email(client):
    unique = uuid.uuid4().hex[:10]
    email = f"admin-search-{unique}@example.com"
    async with database.session_scope() as session:
        await UserRepository(session).create_verified_user(name="Search Target", email=email)
    await database.dispose()

    response = client.get("/api/v1/internal/users", headers=_admin_headers(), params={"search": unique})
    assert response.status_code == 200
    body = response.json()
    emails = {item["email"] for item in body["data"]}
    assert email in emails
    assert body["metadata"]["total"] == 1


@pytest.mark.asyncio
async def test_get_user_by_id_excludes_password_hash(client):
    email = f"admin-detail-{uuid.uuid4().hex[:10]}@example.com"
    async with database.session_scope() as session:
        user = await UserRepository(session).create_verified_user(name="Detail Target", email=email)
    await database.dispose()

    response = client.get(f"/api/v1/internal/users/{user.id}", headers=_admin_headers())
    assert response.status_code == 200
    assert response.json()["data"]["email"] == email
    assert "password_hash" not in response.json()["data"]


def test_get_unknown_user_returns_404(client):
    response = client.get(f"/api/v1/internal/users/{uuid.uuid4()}", headers=_admin_headers())
    assert response.status_code == 404
