"""API-layer tests for `/api/v1/admin/plans` — proxies to payment-service's
real `/api/v1/internal/plans` over the Docker network."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.main import app
from app.repositories.audit_log_repository import AuditLogRepository
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_list_plans_requires_plans_read_permission(client):
    _, token = await create_real_admin(roles=["OPERATIONS"])  # no plans.read

    response = client.get("/api/v1/admin/plans", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_plans_succeeds_for_finance(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get("/api/v1/admin/plans", headers=auth_header(token))

    assert response.status_code == 200
    assert isinstance(response.json()["data"], list)


@pytest.mark.asyncio
async def test_analyst_cannot_write_plans(client):
    """ANALYST has `plans.read` implicitly? No — ANALYST only has
    dashboard.read/users.read (see the seeded mapping), so this asserts
    plans.write is refused for a role that was never granted it."""
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={"slug": "should-not-be-created", "name": "Blocked", "amount": 100, "billing_interval": "MONTHLY"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_and_update_a_plan(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    slug = f"admin-api-{uuid.uuid4().hex[:8]}"

    create_response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={"slug": slug, "name": "Admin API Plan", "amount": 100, "billing_interval": "MONTHLY"},
    )
    assert create_response.status_code == 200
    plan_id = create_response.json()["data"]["id"]

    update_response = client.patch(
        f"/api/v1/admin/plans/{plan_id}", headers=auth_header(token), json={"amount": 250}
    )
    assert update_response.status_code == 200
    assert update_response.json()["data"]["amount"] == 250

    # Admin Panel Phase 1.1 hardening, Phase 1: both mutations must now be
    # visible in admin-service's OWN audit log, not just payment-service's.
    entries = await _admin_audit_entries_for(admin_user.id)
    actions = [(e.action, e.target_id, e.payload.get("success")) for e in entries]
    assert (("plan.create", plan_id, True) in actions)
    assert (("plan.update", plan_id, True) in actions)


@pytest.mark.asyncio
async def test_failed_plan_update_is_still_recorded_in_admin_audit_log(client):
    """Admin Panel Phase 1.1 hardening, Phase 1: a failed downstream call
    was previously invisible to the Admin Panel entirely — this is the gap
    the audit specifically flagged."""
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    nonexistent_plan_id = str(uuid.uuid4())

    response = client.patch(
        f"/api/v1/admin/plans/{nonexistent_plan_id}", headers=auth_header(token), json={"amount": 999}
    )
    assert response.status_code == 404

    entries = await _admin_audit_entries_for(admin_user.id)
    match = next(e for e in entries if e.action == "plan.update" and e.target_id == nonexistent_plan_id)
    assert match.payload["success"] is False
    assert match.payload["requested_changes"] == {"amount": 999}


@pytest.mark.asyncio
async def test_analyst_cannot_update_plan_features(client):
    """Follow Gate / Phase 2: features is just one more field under the
    same plans.write gate `test_analyst_cannot_write_plans` already covers
    for the whole route — this confirms it specifically, since `features`
    is what Follow Gate's plan entitlement actually depends on, not just
    the generic mechanism by inference."""
    admin_user, admin_token = await create_real_admin(roles=["ADMIN"])
    _, analyst_token = await create_real_admin(roles=["ANALYST"])  # no plans.write

    create_response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(admin_token),
        json={
            "slug": f"admin-api-{uuid.uuid4().hex[:8]}", "name": "Follow Gate Test Plan",
            "amount": 100, "billing_interval": "MONTHLY",
        },
    )
    plan_id = create_response.json()["data"]["id"]

    response = client.patch(
        f"/api/v1/admin/plans/{plan_id}",
        headers=auth_header(analyst_token),
        json={"features": {"workflow": {"follow_gate": True}}},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_updating_plan_features_is_audited(client):
    """The exact field Follow Gate's entitlement depends on, going through
    the same admin_audit_log path test_admin_can_create_and_update_a_plan
    already proves for `amount` — confirming it here specifically closes
    the one real gap: no prior test exercised `features` through this route."""
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    create_response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={
            "slug": f"admin-api-{uuid.uuid4().hex[:8]}", "name": "Follow Gate Test Plan",
            "amount": 100, "billing_interval": "MONTHLY",
        },
    )
    plan_id = create_response.json()["data"]["id"]

    update_response = client.patch(
        f"/api/v1/admin/plans/{plan_id}",
        headers=auth_header(token),
        json={"features": {"workflow": {"follow_gate": True}}},
    )

    assert update_response.status_code == 200
    assert update_response.json()["data"]["features"] == {"workflow": {"follow_gate": True}}
    entries = await _admin_audit_entries_for(admin_user.id)
    match = next(e for e in entries if e.action == "plan.update" and e.target_id == plan_id)
    assert match.payload["success"] is True
    assert match.payload["requested_changes"] == {"features": {"workflow": {"follow_gate": True}}}


async def _admin_audit_entries_for(admin_user_id: uuid.UUID) -> list:
    """Own throwaway engine, not the app's shared `database` singleton —
    same reasoning as `_helpers.py`'s `create_real_admin`: `TestClient`
    manages its own event loop for the HTTP calls this runs right after,
    and checking a connection back out on a different loop than it was
    opened on fails with "attached to a different loop" (asyncpg
    connections are loop-bound)."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=50)
    await engine.dispose()
    return [e for e in entries if e.admin_user_id == admin_user_id]
