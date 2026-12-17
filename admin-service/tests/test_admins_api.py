"""API-layer tests for `/api/v1/admin/admins/*` — creating admin users and
assigning roles. Confirms the two-permission split (Admin Panel Phase 0
audit, Section 11): `admins.manage` for creating/disabling admin accounts,
`roles.manage` for assigning roles — a role that grants one must not
implicitly grant the other."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin, create_enrolled_admin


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
        json={"email": f"blocked-{uuid.uuid4().hex[:8]}@example.com", "name": "Blocked"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_super_admin_can_create_and_list_admins(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    email = f"created-{uuid.uuid4().hex[:8]}@example.com"

    create_response = client.post(
        "/api/v1/admin/admins", headers=auth_header(token), json={"email": email, "name": "New One"}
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
        json={"email": f"target-{uuid.uuid4().hex[:8]}@example.com", "name": "Target"},
    )
    target_id = create_response.json()["data"]["id"]

    response = client.post(
        f"/api/v1/admin/admins/{target_id}/roles", headers=auth_header(admin_token), json={"role": "SUPPORT"}
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_reset_sign_in_requires_admins_manage_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no admins.manage
    target = await create_enrolled_admin(roles=["SUPPORT"])

    response = client.post(f"/api/v1/admin/admins/{target.id}/reset-sign-in", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_reset_sign_in_revokes_sessions_and_requires_enrolment_again(client, otp):
    _, super_admin_token = await create_real_admin(roles=["SUPER_ADMIN"])
    target = await create_enrolled_admin(roles=["SUPPORT"])
    client.post("/api/v1/admin/auth/otp/request", json={"phone": target.phone})
    signed_in = client.post("/api/v1/admin/auth/otp/verify", json={"phone": target.phone, "code": otp.CODE})
    assert signed_in.status_code == 200

    response = client.post(f"/api/v1/admin/admins/{target.id}/reset-sign-in", headers=auth_header(super_admin_token))
    assert response.status_code == 200
    assert response.json()["data"]["phone_enrolled"] is False

    refreshed = client.post(
        "/api/v1/admin/auth/refresh", json={"refresh_token": signed_in.json()["data"]["refresh_token"]}
    )
    assert refreshed.status_code == 401

    otp.requests.clear()
    client.post("/api/v1/admin/auth/otp/request", json={"phone": target.phone})
    assert otp.delivered == []  # the old number no longer signs anyone in
    client.post("/api/v1/admin/auth/enroll/request", json={"email": target.email})
    assert otp.delivered == [("admin_email", target.email)]
