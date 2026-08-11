"""API-layer tests for `/api/v1/admin/auth/*`.

Deliberately does NOT exercise a successful `/bootstrap` call through the
real app — bootstrap is designed to succeed at most once ever against the
real `admin` schema (see `AdminAuthService`'s docstring), so a repeatable
automated test asserting success here would only pass on the very first
run and then fail every run after, the exact contamination pattern this
codebase has already hit once with the Analytics Platform's MRR tests. The
one real, successful bootstrap happens during manual live verification,
not in this suite. `test_admin_auth_service.py` covers the actual bootstrap
logic in full, isolated inside a rolled-back transaction.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_bootstrap_rejects_wrong_secret(client):
    response = client.post(
        "/api/v1/admin/auth/bootstrap", json={"secret": "definitely-wrong", "name": "Nope", "password": "a-password"}
    )
    assert response.status_code == 401


def test_login_rejects_unknown_email(client):
    response = client.post("/api/v1/admin/auth/login", json={"email": "nobody@example.com", "password": "whatever"})
    assert response.status_code == 401


def test_me_requires_authentication(client):
    response = client.get("/api/v1/admin/auth/me")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_returns_own_identity_and_permissions(client):
    admin_user, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/auth/me", headers=auth_header(token))

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["admin"]["id"] == str(admin_user.id)
    assert body["admin"]["roles"] == ["ANALYST"]
    assert set(body["permissions"]) == {"dashboard.read", "users.read"}


def test_creator_jwt_is_rejected_by_admin_auth(client):
    """A creator access token (different secret/audience — see
    `app/core/config.py`'s docstring) must never authenticate here."""
    from sendlo_shared.security import create_access_token

    creator_token = create_access_token(
        subject="00000000-0000-0000-0000-000000000000",
        secret_key="change-me-in-production",
        algorithm="HS256",
        issuer="sendlo",
        audience="sendlo-api",
    )

    response = client.get("/api/v1/admin/auth/me", headers=auth_header(creator_token))
    assert response.status_code == 401
