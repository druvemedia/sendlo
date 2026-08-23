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
from tests._helpers import auth_header, create_real_admin, create_real_admin_with_password


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_bootstrap_rejects_wrong_secret(client, monkeypatch):
    """Exercising the "wrong secret" rejection path requires bootstrap to
    actually be configured (`ADMIN_BOOTSTRAP_EMAIL`/`ADMIN_BOOTSTRAP_SECRET`)
    — real deployments configure this via their own `.env` (and correctly
    leave it unset by default otherwise, per `.env.example`'s own comment),
    but a hermetic test must not depend on that ambient, out-of-band state
    to reach its target code path — a from-scratch environment with no
    `.env` at all (like CI) would otherwise short-circuit on
    `bootstrap_service.py`'s earlier "not configured" check (422) before
    ever reaching the wrong-secret comparison this test means to assert on.
    """
    from app.api.deps import settings as admin_settings

    monkeypatch.setattr(admin_settings, "admin_bootstrap_email", "bootstrap-test@example.com")
    monkeypatch.setattr(admin_settings, "admin_bootstrap_secret", "test-only-bootstrap-secret")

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
    # Admin Control Plane project: `features.read` was added to ANALYST's
    # grants (see `test_rbac_permission_matrix.py`'s `EXPECTED_MATRIX` for
    # the authoritative, per-role pin).
    assert set(body["permissions"]) == {"dashboard.read", "users.read", "features.read"}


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


@pytest.mark.asyncio
async def test_login_returns_access_and_refresh_tokens(client):
    admin_user = await create_real_admin_with_password(roles=["ANALYST"])

    response = client.post(
        "/api/v1/admin/auth/login", json={"email": admin_user.email, "password": "a-real-password-1"}
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["access_token"] and body["refresh_token"]
    assert body["access_token"] != body["refresh_token"]
    assert body["expires_in"] > 0


@pytest.mark.asyncio
async def test_refresh_issues_a_new_token_pair(client):
    admin_user = await create_real_admin_with_password(roles=["ANALYST"])
    login_response = client.post(
        "/api/v1/admin/auth/login", json={"email": admin_user.email, "password": "a-real-password-1"}
    )
    refresh_token = login_response.json()["data"]["refresh_token"]

    response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})

    assert response.status_code == 200
    assert response.json()["data"]["refresh_token"] != refresh_token


@pytest.mark.asyncio
async def test_refresh_rejects_a_reused_token(client):
    admin_user = await create_real_admin_with_password(roles=["ANALYST"])
    login_response = client.post(
        "/api/v1/admin/auth/login", json={"email": admin_user.email, "password": "a-real-password-1"}
    )
    refresh_token = login_response.json()["data"]["refresh_token"]
    client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})  # rotates it out

    response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_the_session_so_refresh_then_fails(client):
    admin_user = await create_real_admin_with_password(roles=["ANALYST"])
    login_response = client.post(
        "/api/v1/admin/auth/login", json={"email": admin_user.email, "password": "a-real-password-1"}
    )
    data = login_response.json()["data"]

    logout_response = client.post("/api/v1/admin/auth/logout", headers=auth_header(data["access_token"]))
    assert logout_response.status_code == 200

    refresh_response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": data["refresh_token"]})
    assert refresh_response.status_code == 401


def test_logout_requires_authentication(client):
    response = client.post("/api/v1/admin/auth/logout")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_password_forgot_does_not_reveal_whether_the_email_exists(client):
    response = client.post("/api/v1/admin/auth/password/forgot", json={"email": "nobody-at-all@example.com"})
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_password_reset_rejects_wrong_code(client):
    admin_user = await create_real_admin_with_password(roles=["ANALYST"])

    response = client.post(
        "/api/v1/admin/auth/password/reset",
        json={"email": admin_user.email, "code": "000000", "new_password": "a-new-password-1"},
    )
    assert response.status_code == 422
