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


# ---------------------------------------------------------------------
# Admin Control Plane project: lifecycle routes.
# ---------------------------------------------------------------------
async def _seed_user(name: str = "Lifecycle User") -> uuid.UUID:
    """API-layer tests here can't register a real account through
    `/auth/register/*` (OTP-gated), so lifecycle tests seed a user via
    direct repository access — matching `test_list_users_search_matches_by_email`'s
    existing async-setup-then-dispose pattern in this same file."""
    unique = uuid.uuid4().hex[:10]
    async with database.session_scope() as session:
        user = await UserRepository(session).create_verified_user(name=name, email=f"lifecycle-{unique}@example.com")
        user_id = user.id
    await database.dispose()
    return user_id


@pytest.mark.asyncio
async def test_admin_update_user_name_and_phone(client):
    user_id = await _seed_user()
    unique_phone = f"+9198{uuid.uuid4().int % 10**8:08d}"  # see _unique_phone in test_auth_api.py

    response = client.patch(
        f"/api/v1/internal/users/{user_id}", headers=_admin_headers(), json={"name": "Renamed", "phone": unique_phone}
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["name"] == "Renamed"
    assert data["phone"] == unique_phone
    assert data["phone_verified"] is False  # admin-set, not OTP-verified


def test_admin_update_user_requires_service_credential(client):
    response = client.patch(f"/api/v1/internal/users/{uuid.uuid4()}", json={"name": "X"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_admin_update_user_rejects_unknown_field(client):
    user_id = await _seed_user()
    response = client.patch(
        f"/api/v1/internal/users/{user_id}", headers=_admin_headers(), json={"email": "new@example.com"}
    )
    assert response.status_code == 422


def test_admin_update_unknown_user_returns_404(client):
    response = client.patch(f"/api/v1/internal/users/{uuid.uuid4()}", headers=_admin_headers(), json={"name": "X"})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_admin_suspend_then_reactivate_user(client):
    user_id = await _seed_user()

    suspended = client.patch(
        f"/api/v1/internal/users/{user_id}/status", headers=_admin_headers(), json={"is_active": False, "reason": "abuse"}
    )
    assert suspended.status_code == 200
    assert suspended.json()["data"]["is_active"] is False

    already = client.patch(
        f"/api/v1/internal/users/{user_id}/status", headers=_admin_headers(), json={"is_active": False}
    )
    assert already.status_code == 409

    reactivated = client.patch(
        f"/api/v1/internal/users/{user_id}/status", headers=_admin_headers(), json={"is_active": True}
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["data"]["is_active"] is True


@pytest.mark.asyncio
async def test_admin_delete_then_restore_user(client):
    user_id = await _seed_user()

    deleted = client.request(
        "DELETE", f"/api/v1/internal/users/{user_id}", headers=_admin_headers(), json={"reason": "requested"}
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted_at"] is not None

    # Excluded from the default (non-admin-detail) listing.
    listing = client.get("/api/v1/internal/users", headers=_admin_headers())
    assert str(user_id) not in {item["id"] for item in listing.json()["data"]}

    # Still fetchable by id (admin detail view always includes deleted).
    detail = client.get(f"/api/v1/internal/users/{user_id}", headers=_admin_headers())
    assert detail.status_code == 200
    assert detail.json()["data"]["deleted_at"] is not None

    again = client.request(
        "DELETE", f"/api/v1/internal/users/{user_id}", headers=_admin_headers(), json={"reason": "x"}
    )
    assert again.status_code == 409

    restored = client.post(f"/api/v1/internal/users/{user_id}/restore", headers=_admin_headers())
    assert restored.status_code == 200
    assert restored.json()["data"]["deleted_at"] is None
    assert restored.json()["data"]["is_active"] is True


def test_admin_delete_requires_a_reason(client):
    response = client.request(
        "DELETE", f"/api/v1/internal/users/{uuid.uuid4()}", headers=_admin_headers(), json={"reason": ""}
    )
    assert response.status_code == 422


def test_admin_restore_unknown_user_returns_404(client):
    response = client.post(f"/api/v1/internal/users/{uuid.uuid4()}/restore", headers=_admin_headers())
    assert response.status_code == 404
