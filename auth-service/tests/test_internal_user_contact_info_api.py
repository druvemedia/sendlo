"""API-layer tests for `GET /api/v1/internal/users/{id}/contact-info`
(Notification Platform project, Gate 2) — the one internal route gated by
`get_service_caller` (plain peer-service credential check) instead of
`get_admin_service_caller` (which additionally requires the caller to
identify as `admin-service` and supply an acting-admin header — neither
applies to this plain, unattended data lookup). See
`app/api/deps.py`/`build_service_auth_dependency`'s docstrings for why the
distinction matters."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.user_repository import UserRepository

settings = get_settings()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_contact_info_requires_the_shared_credential(client):
    response = client.get(f"/api/v1/internal/users/{uuid.uuid4()}/contact-info")
    assert response.status_code == 401


def test_contact_info_rejects_wrong_credential(client):
    response = client.get(
        f"/api/v1/internal/users/{uuid.uuid4()}/contact-info",
        headers={"Authorization": "Bearer not-the-real-credential"},
    )
    assert response.status_code == 401


def test_contact_info_does_not_require_admin_identity_or_admin_user_header(client):
    """The whole point of `get_service_caller` vs `get_admin_service_caller`
    — a bare bearer credential is sufficient, no `X-Admin-Service-Identity`/
    `X-Admin-User-ID` needed."""
    response = client.get(
        f"/api/v1/internal/users/{uuid.uuid4()}/contact-info",
        headers={"Authorization": f"Bearer {settings.admin_service_credential}"},
    )
    # 404 (user doesn't exist), not 401 — proves the credential alone was accepted.
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_contact_info_returns_email_and_phone_only():
    email = f"contact-info-{uuid.uuid4().hex[:10]}@example.com"
    async with database.session_scope() as session:
        user = await UserRepository(session).create_verified_user(name="Contact Target", email=email)
        user_id = user.id
    await database.dispose()

    with TestClient(app) as c:
        response = c.get(
            f"/api/v1/internal/users/{user_id}/contact-info",
            headers={"Authorization": f"Bearer {settings.admin_service_credential}"},
        )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["email"] == email
    assert set(data.keys()) == {"email", "phone"}  # never name/password/verification-state/anything else
