"""API-layer tests for `/api/v1/admin/subscriptions/*` entitlement-override
and manual-assignment routes (Usage & Limits Tracking, Phase 3) — proxies
to payment-service's real `/api/v1/internal/subscriptions/*` over the
Docker network, same pattern as `test_plans_api.py`.
"""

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


async def _admin_audit_entries_for(admin_user_id: uuid.UUID) -> list:
    """Own throwaway engine, not the app's shared `database` singleton -
    same reasoning as `test_plans_api.py`'s own helper of this name."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=50)
    await engine.dispose()
    return [e for e in entries if e.admin_user_id == admin_user_id]


def _enterprise_plan_id(client, token) -> str:
    response = client.get("/api/v1/admin/plans", headers=auth_header(token))
    assert response.status_code == 200
    plan = next(p for p in response.json()["data"] if p["slug"] == "enterprise")
    return plan["id"]


def _assign_new_subscription(client, token) -> tuple[str, str]:
    """Returns (subscription_id, user_id) for a freshly admin-assigned
    Enterprise subscription — real setup through the real API, not a
    hand-crafted DB row, so these tests exercise the actual proxy path."""
    admin_writer_token = token
    plan_id = _enterprise_plan_id(client, admin_writer_token)
    user_id = str(uuid.uuid4())

    response = client.post(
        "/api/v1/admin/subscriptions/admin-assign",
        headers=auth_header(admin_writer_token),
        json={"user_id": user_id, "plan_id": plan_id},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"], user_id


@pytest.mark.asyncio
async def test_admin_assign_plan_requires_subscriptions_write_permission(client):
    _, token = await create_real_admin(roles=["SUPPORT"])  # subscriptions.read only

    response = client.post(
        "/api/v1/admin/subscriptions/admin-assign",
        headers=auth_header(token),
        json={"user_id": str(uuid.uuid4()), "plan_id": str(uuid.uuid4())},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_assign_plan_creates_a_real_subscription_and_is_audited(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])

    subscription_id, _user_id = _assign_new_subscription(client, token)
    assert subscription_id

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        audit_entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=50)
    await engine.dispose()

    matches = [e for e in audit_entries if e.action == "subscription.admin_assign" and e.target_id == subscription_id]
    assert matches, "admin_assign_plan mutation was not recorded in admin-service's own audit log"
    assert matches[0].admin_user_id == admin_user.id
    assert matches[0].payload["success"] is True


@pytest.mark.asyncio
async def test_admin_cancel_subscription_requires_subscriptions_write_permission(client):
    _, admin_token = await create_real_admin(roles=["ADMIN"])
    _, support_token = await create_real_admin(roles=["SUPPORT"])  # subscriptions.read only
    subscription_id, _user_id = _assign_new_subscription(client, admin_token)

    response = client.post(
        f"/api/v1/admin/subscriptions/{subscription_id}/cancel",
        headers=auth_header(support_token),
        json={"refund": False},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_cancel_subscription_cancels_and_is_audited(client):
    """The admin-assigned subscription used here is MANUAL renewal mode
    (no provider_subscription_id) - real proof the cancel path doesn't
    require a live Razorpay mock for this shape of subscription."""
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    subscription_id, _user_id = _assign_new_subscription(client, token)

    response = client.post(
        f"/api/v1/admin/subscriptions/{subscription_id}/cancel",
        headers=auth_header(token),
        json={"refund": False, "reason": "test cancellation"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "CANCELLED"

    entries = await _admin_audit_entries_for(admin_user.id)
    matches = [e for e in entries if e.action == "subscription.admin_cancelled" and e.target_id == subscription_id]
    assert matches, "admin_cancel_subscription mutation was not recorded in admin-service's own audit log"
    assert matches[0].payload["success"] is True
    assert matches[0].payload["requested"] == {"refund": False, "reason": "test cancellation"}


@pytest.mark.asyncio
async def test_set_get_and_delete_entitlement_override_round_trip(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    subscription_id, _ = _assign_new_subscription(client, token)

    get_before = client.get(f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides", headers=auth_header(token))
    assert get_before.status_code == 200
    assert get_before.json()["data"] is None  # nothing set yet

    set_response = client.put(
        f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides",
        headers=auth_header(token),
        json={"limits_override": {"accounts": 500}, "features_override": {}, "note": "big deal"},
    )
    assert set_response.status_code == 200, set_response.text
    assert set_response.json()["data"]["limits_override"] == {"accounts": 500}

    get_after = client.get(f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides", headers=auth_header(token))
    assert get_after.json()["data"]["limits_override"] == {"accounts": 500}
    assert get_after.json()["data"]["note"] == "big deal"

    delete_response = client.delete(
        f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides", headers=auth_header(token)
    )
    assert delete_response.status_code == 200

    get_final = client.get(f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides", headers=auth_header(token))
    assert get_final.json()["data"] is None


@pytest.mark.asyncio
async def test_set_entitlement_override_requires_subscriptions_write_permission(client):
    # Both admins created before any TestClient call - interleaving a
    # `create_real_admin` (its own `database.session_scope()`, pytest-
    # asyncio's function loop) between two rounds of `TestClient` requests
    # (its own internal loop) hits the documented cross-event-loop pool
    # issue; front-loading both avoids it, same fix already applied
    # elsewhere in this test suite (see `test_admins_api.py`).
    _, writer_token = await create_real_admin(roles=["ADMIN"])
    _, reader_token = await create_real_admin(roles=["SUPPORT"])
    subscription_id, _ = _assign_new_subscription(client, writer_token)

    response = client.put(
        f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides",
        headers=auth_header(reader_token),
        json={"limits_override": {"accounts": 1}, "features_override": {}, "note": None},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_set_entitlement_override_rejects_unknown_metric_key(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    subscription_id, _ = _assign_new_subscription(client, token)

    response = client.put(
        f"/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides",
        headers=auth_header(token),
        json={"limits_override": {"abc123": 1}, "features_override": {}, "note": None},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_subscriptions_summary_requires_subscriptions_read_permission(client):
    """Super Admin Control Plane project, Part J."""
    _, token = await create_real_admin(roles=["ANALYST"])  # no subscriptions.read

    response = client.get("/api/v1/admin/subscriptions/summary", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_subscriptions_summary_proxies_the_real_payment_service_response(client):
    _, token = await create_real_admin(roles=["SUPPORT"])  # has subscriptions.read

    response = client.get("/api/v1/admin/subscriptions/summary", headers=auth_header(token))

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data["by_status"].keys()) == {"PENDING", "TRIAL", "ACTIVE", "PAST_DUE", "CANCELLED", "EXPIRED"}
    assert data["total"] == sum(data["by_status"].values())
