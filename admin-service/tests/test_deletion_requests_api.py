"""Real cross-service integration tests for Sendlo V1.1.1's Super Admin
deletion-request review (`/api/v1/admin/deletion-requests/*`) and the
permanent-delete / restore bypass guards — admin-service → the real running
auth-service container, same pattern as `test_users_api.py`.

auth-service's creator/public deletion routes are flag-gated (off), so each
test seeds its own committed auth user + PENDING request directly in the
`auth` schema — with the exact DB-clock deadline expressions the
repository uses — and removes them afterwards.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.main import app
from tests._helpers import auth_header, create_real_admin

settings = get_settings()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _asql(statement: str, params: dict | None = None, *, fetch: bool = False):
    """Own throwaway engine, not the app's loop-bound `database` singleton."""
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params or {})
            return result.all() if fetch else None
    finally:
        await engine.dispose()


def _sql(statement: str, params: dict | None = None, *, fetch: bool = False):
    """Sync wrapper for the (sync) fixture — never call from an async test."""
    return asyncio.run(_asql(statement, params, fetch=fetch))


@pytest.fixture
def pending_request():
    """A committed auth user with a committed PENDING deletion request."""
    user_id, request_id = uuid.uuid4(), uuid.uuid4()
    _sql(
        "INSERT INTO auth.users (id, name, email, is_active, deletion_requested_at) "
        "VALUES (:u, 'Deletion Review', :e, true, now())",
        {"u": user_id, "e": f"adm-del-{uuid.uuid4().hex[:10]}@example.com"},
    )
    _sql(
        "INSERT INTO auth.account_deletion_requests (id, user_id, status, channel, requested_at, cancel_until, deadline_at) "
        "VALUES (:r, :u, 'PENDING', 'APP', now(), now() + interval '7 days', now() + interval '14 days')",
        {"r": request_id, "u": user_id},
    )
    yield str(user_id), str(request_id)
    _sql("DELETE FROM auth.account_deletion_requests WHERE id = :r", {"r": request_id})
    _sql("DELETE FROM auth.users WHERE id = :u", {"u": user_id})


async def _audit(action: str, target_id: str) -> list:
    return await _asql(
        "SELECT payload->>'success', payload FROM admin.admin_audit_log WHERE action = :a AND target_id = :t "
        "ORDER BY created_at",
        {"a": action, "t": target_id},
        fetch=True,
    )


# ---------------------------------------------------------------------------
# Visibility (users.read)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_list_and_detail_visible_with_users_read(client, pending_request):
    _, request_id = pending_request
    _, analyst = await create_real_admin(roles=["ANALYST"])  # users.read only

    listing = client.get("/api/v1/admin/deletion-requests", headers=auth_header(analyst), params={"status": "PENDING"})
    assert listing.status_code == 200
    assert request_id in {item["id"] for item in listing.json()["data"]}
    assert listing.json()["metadata"]["total"] >= 1

    detail = client.get(f"/api/v1/admin/deletion-requests/{request_id}", headers=auth_header(analyst))
    assert detail.status_code == 200
    body = detail.json()["data"]
    assert body["status"] == "PENDING" and body["can_cancel"] is True and body["is_review_overdue"] is False


@pytest.mark.asyncio
async def test_list_requires_users_read(client):
    _, finance = await create_real_admin(roles=["FINANCE"])  # no users.read
    assert client.get("/api/v1/admin/deletion-requests", headers=auth_header(finance)).status_code == 403


# ---------------------------------------------------------------------------
# Approve / reject: SUPER_ADMIN only
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["ADMIN", "SUPPORT", "OPERATIONS"])
async def test_non_super_admins_cannot_approve_or_reject(client, pending_request, role):
    _, request_id = pending_request
    _, token = await create_real_admin(roles=[role])
    assert client.post(f"/api/v1/admin/deletion-requests/{request_id}/approve", headers=auth_header(token)).status_code == 403
    assert (
        client.post(
            f"/api/v1/admin/deletion-requests/{request_id}/reject",
            headers=auth_header(token),
            json={"reason_code": "LEGAL_HOLD"},
        ).status_code
        == 403
    )


@pytest.mark.asyncio
async def test_super_admin_approve_records_decision_and_audit_and_repeat_is_409(client, pending_request):
    _, request_id = pending_request
    super_admin, token = await create_real_admin(roles=["SUPER_ADMIN"])

    approved = client.post(f"/api/v1/admin/deletion-requests/{request_id}/approve", headers=auth_header(token))
    assert approved.status_code == 200, approved.text
    data = approved.json()["data"]
    assert data["status"] == "APPROVED"
    assert data["decided_by_admin_id"] == str(super_admin.id)
    assert data["deletion_started_at"] is None  # a decision, not an execution

    again = client.post(f"/api/v1/admin/deletion-requests/{request_id}/approve", headers=auth_header(token))
    assert again.status_code == 409

    audit = await _audit("deletion_request.approved", request_id)
    assert [row[0] for row in audit] == ["true", "false"]  # success, then the failed repeat
    assert audit[0][1]["after"]["status"] == "APPROVED"
    assert "user_reason" not in str(audit[0][1])  # no free text in the audit log


@pytest.mark.asyncio
async def test_super_admin_reject_requires_predefined_reason(client, pending_request):
    _, request_id = pending_request
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])

    bad = client.post(
        f"/api/v1/admin/deletion-requests/{request_id}/reject",
        headers=auth_header(token),
        json={"reason_code": "UNPAID_BALANCE"},
    )
    assert bad.status_code == 422

    ok = client.post(
        f"/api/v1/admin/deletion-requests/{request_id}/reject",
        headers=auth_header(token),
        json={"reason_code": "ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION", "note": "ticket 42"},
    )
    assert ok.status_code == 200
    assert ok.json()["data"]["status"] == "REJECTED"
    assert [row[0] for row in await _audit("deletion_request.rejected", request_id)] == ["false", "true"]


# ---------------------------------------------------------------------------
# Bypass protection on existing routes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_manual_hard_delete_refused_while_request_open_and_nothing_purged(client, pending_request):
    user_id, request_id = pending_request
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])

    response = client.post(
        f"/api/v1/admin/users/{user_id}/hard-delete", headers=auth_header(token), json={"reason": "manual attempt"}
    )
    assert response.status_code == 409
    # Refused BEFORE the saga: no operation exists, no step ran.
    operations = await _asql(
        "SELECT count(*) FROM admin.deletion_operations WHERE target_id = :t", {"t": user_id}, fetch=True
    )
    assert operations[0][0] == 0
    refused = await _audit("user.hard_delete_refused", user_id)
    assert refused and refused[0][1]["deletion_request_id"] == request_id


@pytest.mark.asyncio
async def test_restore_refused_while_request_open(client, pending_request):
    user_id, _ = pending_request
    _, admin_token = await create_real_admin(roles=["ADMIN"])  # holds users.delete + users.restore

    soft = client.request(
        "DELETE", f"/api/v1/admin/users/{user_id}", headers=auth_header(admin_token), json={"reason": "test"}
    )
    assert soft.status_code == 200
    restore = client.post(f"/api/v1/admin/users/{user_id}/restore", headers=auth_header(admin_token))
    assert restore.status_code == 409
