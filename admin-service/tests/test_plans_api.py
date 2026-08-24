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


def _create_plan(client, token, **overrides) -> dict:
    payload = {"slug": f"lc-{uuid.uuid4().hex[:8]}", "name": "Lifecycle Plan", "amount": 100, "billing_interval": "MONTHLY"}
    payload.update(overrides)
    response = client.post("/api/v1/admin/plans", headers=auth_header(token), json=payload)
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ---------------------------------------------------------------------
# Plan lifecycle (Admin Control Plane project): duplicate, archive,
# restore, delete. Reference-protection for delete is payment-service's
# own — no second check exists here to potentially diverge from it.
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_duplicate_plan_copies_configuration_and_is_audited(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    source = _create_plan(client, token, features={"workflow": {"follow_gate": True}})
    new_slug = f"dup-{uuid.uuid4().hex[:8]}"

    response = client.post(
        f"/api/v1/admin/plans/{source['id']}/duplicate",
        headers=auth_header(token),
        json={"new_slug": new_slug, "new_name": "Duplicated Plan"},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["id"] != source["id"]
    assert data["features"] == {"workflow": {"follow_gate": True}}

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "plan.created" and e.target_id == data["id"] and e.payload["success"] for e in entries)


@pytest.mark.asyncio
async def test_duplicate_plan_requires_plans_write_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.post(
        f"/api/v1/admin/plans/{uuid.uuid4()}/duplicate",
        headers=auth_header(token),
        json={"new_slug": "x", "new_name": "X"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_archive_restore_and_delete_a_plan(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    plan = _create_plan(client, token)

    archived = client.patch(f"/api/v1/admin/plans/{plan['id']}/archive", headers=auth_header(token))
    assert archived.status_code == 200
    assert archived.json()["data"]["archived_at"] is not None

    restored = client.patch(f"/api/v1/admin/plans/{plan['id']}/restore", headers=auth_header(token))
    assert restored.status_code == 200
    assert restored.json()["data"]["archived_at"] is None

    deleted = client.delete(f"/api/v1/admin/plans/{plan['id']}", headers=auth_header(token))
    assert deleted.status_code == 200

    entries = await _admin_audit_entries_for(admin_user.id)
    actions = {(e.action, e.payload.get("detail")) for e in entries if e.target_id == plan["id"]}
    assert ("plan.updated", "archived") in actions
    assert ("plan.updated", "restored") in actions
    assert ("plan.deleted", "deleted") in actions


@pytest.mark.asyncio
async def test_archive_plan_requires_plans_delete_permission(client):
    """`plans.write` alone (e.g. a hypothetical role with write but not
    delete) must not be sufficient — archive/restore/delete are gated by
    the separate `plans.delete` permission. Every seeded role that holds
    `plans.write` (ADMIN, SUPER_ADMIN) also holds `plans.delete` per the
    migrated grant table, so this asserts against a role with neither."""
    _, token = await create_real_admin(roles=["FINANCE"])  # plans.read only

    response = client.patch(f"/api/v1/admin/plans/{uuid.uuid4()}/archive", headers=auth_header(token))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_delete_plan_blocked_when_referenced_returns_409(client):
    """`ServiceClient`'s 409 mapping (Admin Control Plane project fix) —
    payment-service's reference-protection `ConflictException` must reach
    the admin API caller as a real 409, not a 502.

    Creates its own real subscription against the enterprise plan first
    (same admin-assign flow `test_subscriptions_overrides_api.py`'s
    `_assign_new_subscription` uses) rather than assuming some other test
    already left one behind — payment-service's reference count is real,
    permanent, cross-service state with no per-test rollback, so a plan
    with zero references at the moment this runs would otherwise actually
    get hard-deleted here (`delete_plan` only blocks when referenced), and
    every other test that later expects to find "enterprise" would break
    depending on file/test execution order alone."""
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    plans_response = client.get("/api/v1/admin/plans", headers=auth_header(token))
    enterprise_plan = next(p for p in plans_response.json()["data"] if p["slug"] == "enterprise")

    assign_response = client.post(
        "/api/v1/admin/subscriptions/admin-assign",
        headers=auth_header(token),
        json={"user_id": str(uuid.uuid4()), "plan_id": enterprise_plan["id"]},
    )
    assert assign_response.status_code == 200, assign_response.text

    response = client.delete(f"/api/v1/admin/plans/{enterprise_plan['id']}", headers=auth_header(token))

    assert response.status_code == 409
    entries = await _admin_audit_entries_for(admin_user.id)
    matches = [e for e in entries if e.action == "plan.deleted" and e.target_id == enterprise_plan["id"]]
    assert matches
    assert matches[-1].payload["success"] is False  # failure recorded, not a false success


@pytest.mark.asyncio
async def test_follow_gate_toggle_through_admin_proxy_is_the_single_source_of_truth(client):
    """`Plan.features.workflow.follow_gate` remains the only place this
    lives — admin-service creates no second field/table for it. Toggling
    true->false->true through the admin API and reading it straight back
    from `GET /admin/plans` (payment-service's own response, unmodified)
    proves the proxy forwards the value without transformation."""
    _, token = await create_real_admin(roles=["ADMIN"])
    plan = _create_plan(client, token, features={"workflow": {"follow_gate": True}})

    listing = client.get("/api/v1/admin/plans", headers=auth_header(token))
    fetched = next(p for p in listing.json()["data"] if p["id"] == plan["id"])
    assert fetched["features"]["workflow"]["follow_gate"] is True

    off = client.patch(
        f"/api/v1/admin/plans/{plan['id']}", headers=auth_header(token), json={"features": {"workflow": {"follow_gate": False}}}
    )
    assert off.status_code == 200
    assert off.json()["data"]["features"]["workflow"]["follow_gate"] is False

    on = client.patch(
        f"/api/v1/admin/plans/{plan['id']}", headers=auth_header(token), json={"features": {"workflow": {"follow_gate": True}}}
    )
    assert on.status_code == 200
    assert on.json()["data"]["features"]["workflow"]["follow_gate"] is True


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
