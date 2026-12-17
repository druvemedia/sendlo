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
from tests._helpers import auth_header, create_real_admin, create_enrolled_admin

AUTH = "/api/v1/admin/auth"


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
        "/api/v1/admin/auth/bootstrap", json={"secret": "definitely-wrong", "name": "Nope"}
    )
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


def _sign_in(client, otp, admin_user) -> dict:
    client.post(f"{AUTH}/otp/request", json={"phone": admin_user.phone})
    response = client.post(f"{AUTH}/otp/verify", json={"phone": admin_user.phone, "code": otp.CODE})
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_refresh_issues_a_new_token_pair(client, otp):
    admin_user = await create_enrolled_admin(roles=["ANALYST"])
    refresh_token = _sign_in(client, otp, admin_user)["refresh_token"]

    response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})

    assert response.status_code == 200
    assert response.json()["data"]["refresh_token"] != refresh_token


@pytest.mark.asyncio
async def test_refresh_rejects_a_reused_token(client, otp):
    admin_user = await create_enrolled_admin(roles=["ANALYST"])
    refresh_token = _sign_in(client, otp, admin_user)["refresh_token"]
    client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})  # rotates it out

    response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": refresh_token})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_the_session_so_refresh_then_fails(client, otp):
    admin_user = await create_enrolled_admin(roles=["ANALYST"])
    data = _sign_in(client, otp, admin_user)

    logout_response = client.post("/api/v1/admin/auth/logout", headers=auth_header(data["access_token"]))
    assert logout_response.status_code == 200

    refresh_response = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": data["refresh_token"]})
    assert refresh_response.status_code == 401


def test_logout_requires_authentication(client):
    response = client.post("/api/v1/admin/auth/logout")
    assert response.status_code == 401


@pytest.mark.parametrize("phone", ["+14155552671", "+447911123456", "+912223456789"])
def test_sign_in_accepts_indian_mobile_numbers_only(client, phone):
    for path, extra in (("request", {}), ("verify", {"code": "000000"})):
        response = client.post(f"{AUTH}/otp/{path}", json={"phone": phone, **extra})
        assert response.status_code == 422
        assert response.json()["errors"] == [
            {"field": "phone", "message": "Only Indian mobile numbers (+91) are supported"}
        ]


def test_searching_users_by_number_does_not_log_the_number(capfd):
    """The number goes to auth-service as a URL parameter, which httpx logs."""
    import logging

    from sendlo_shared.logging import configure_logging

    root, httpx_logger = logging.getLogger(), logging.getLogger("httpx")
    saved = list(root.handlers), root.level, httpx_logger.level
    try:
        configure_logging("admin-service", "DEBUG", protect_credentials=True)
        assert not httpx_logger.isEnabledFor(logging.INFO)
        httpx_logger.warning("GET http://auth-service/api/v1/internal/users?search=%2B919876543210")
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        httpx_logger.setLevel(saved[2])
    out = capfd.readouterr().out
    assert "internal/users?search=" in out and "9876543210" not in out
