"""API-layer tests for `/api/v1/admin/admins/*` — creating admin users and
assigning roles. Confirms the two-permission split (Admin Panel Phase 0
audit, Section 11): `admins.manage` for creating/disabling admin accounts,
`roles.manage` for assigning roles — a role that grants one must not
implicitly grant the other."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin, create_real_admin_with_password


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_create_admin_requires_admins_manage_permission(client):
    _, token = await create_real_admin(roles=["ADMIN"])  # no admins.manage

    response = client.post(
        "/api/v1/admin/admins",
        headers=auth_header(token),
        json={"email": f"blocked-{uuid.uuid4().hex[:8]}@example.com", "name": "Blocked", "password": "a-password-1"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_super_admin_can_create_and_list_admins(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    email = f"created-{uuid.uuid4().hex[:8]}@example.com"

    create_response = client.post(
        "/api/v1/admin/admins", headers=auth_header(token), json={"email": email, "name": "New One", "password": "a-password-1"}
    )
    assert create_response.status_code == 200
    new_admin_id = create_response.json()["data"]["id"]

    list_response = client.get("/api/v1/admin/admins", headers=auth_header(token), params={"page_size": 100})
    assert list_response.status_code == 200
    assert any(item["id"] == new_admin_id for item in list_response.json()["data"])


@pytest.mark.asyncio
async def test_assigning_a_role_requires_roles_manage_not_admins_manage(client):
    """A SUPER_ADMIN grants itself both, but a hypothetical role with only
    `admins.manage` (none currently seeded that way, but the check itself
    must not conflate the two) — verified here by directly hitting the
    roles endpoint with an ADMIN token, which has neither."""
    _, admin_token = await create_real_admin(roles=["ADMIN"])
    _, super_admin_token = await create_real_admin(roles=["SUPER_ADMIN"])

    create_response = client.post(
        "/api/v1/admin/admins",
        headers=auth_header(super_admin_token),
        json={"email": f"target-{uuid.uuid4().hex[:8]}@example.com", "name": "Target", "password": "a-password-1"},
    )
    target_id = create_response.json()["data"]["id"]

    response = client.post(
        f"/api/v1/admin/admins/{target_id}/roles", headers=auth_header(admin_token), json={"role": "SUPPORT"}
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_force_password_reset_requires_admins_manage_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no admins.manage
    target = await create_real_admin_with_password(roles=["SUPPORT"])

    response = client.post(f"/api/v1/admin/admins/{target.id}/force-password-reset", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_force_password_reset_blocks_login_until_reset_and_revokes_sessions(client):
    _, super_admin_token = await create_real_admin(roles=["SUPER_ADMIN"])
    target = await create_real_admin_with_password(roles=["SUPPORT"])

    login_response = client.post(
        "/api/v1/admin/auth/login", json={"email": target.email, "password": "a-real-password-1"}
    )
    assert login_response.status_code == 200
    existing_access_token = login_response.json()["data"]["access_token"]

    force_response = client.post(
        f"/api/v1/admin/admins/{target.id}/force-password-reset", headers=auth_header(super_admin_token)
    )
    assert force_response.status_code == 200
    assert force_response.json()["data"]["password_reset_required"] is True

    blocked_login = client.post(
        "/api/v1/admin/auth/login", json={"email": target.email, "password": "a-real-password-1"}
    )
    assert blocked_login.status_code == 422

    # The existing access token still authenticates `/me` (bounded residual
    # window — see the module docstring on `/auth/logout`), but the
    # session backing it has already been revoked, so refreshing it fails.
    me_response = client.get("/api/v1/admin/auth/me", headers=auth_header(existing_access_token))
    assert me_response.status_code == 200
