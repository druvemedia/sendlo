"""API-layer tests for `/api/v1/admin/features/*` — proxies to
payment-service's real `/api/v1/internal/features` over the Docker
network, same integration-test pattern as `test_plans_api.py`.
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
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=100)
    await engine.dispose()
    return [e for e in entries if e.admin_user_id == admin_user_id]


def test_list_features_requires_authentication(client):
    response = client.get("/api/v1/admin/features")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_features_requires_features_read_permission(client):
    """Every seeded role holds `features.read` except... none are excluded
    per the migrated grant table (all six roles hold it) — so this asserts
    a genuinely unauthenticated-permission-wise case is impossible to
    construct from real roles; instead confirm ANALYST (minimal role) can
    still read it, proving the broad-read posture is real, not assumed."""
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/features", headers=auth_header(token))

    assert response.status_code == 200
    keys = {f["key"] for f in response.json()["data"]}
    assert "workflow.follow_gate" in keys


@pytest.mark.asyncio
async def test_create_feature_requires_features_write_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # features.read only

    response = client.post(
        "/api/v1/admin/features",
        headers=auth_header(token),
        json={"key": f"test.blocked.{uuid.uuid4().hex[:8]}", "name": "Blocked", "type": "BOOLEAN"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_support_and_operations_cannot_write_features(client):
    """features.write is ADMIN-only per the migrated grant table —
    SUPPORT/OPERATIONS hold features.read but not features.write."""
    _, support_token = await create_real_admin(roles=["SUPPORT"])
    _, ops_token = await create_real_admin(roles=["OPERATIONS"])

    for token in (support_token, ops_token):
        response = client.post(
            "/api/v1/admin/features",
            headers=auth_header(token),
            json={"key": f"test.blocked.{uuid.uuid4().hex[:8]}", "name": "Blocked", "type": "BOOLEAN"},
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_update_and_deprecate_feature_is_audited(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    key = f"test.custom.{uuid.uuid4().hex[:8]}"

    create_response = client.post(
        "/api/v1/admin/features",
        headers=auth_header(token),
        json={"key": key, "name": "Custom Feature", "type": "BOOLEAN", "default_value": False},
    )
    assert create_response.status_code == 200, create_response.text
    feature_id = create_response.json()["data"]["id"]

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "feature.created" and e.target_id == feature_id and e.payload["success"] for e in entries)

    update_response = client.patch(
        f"/api/v1/admin/features/{feature_id}", headers=auth_header(token), json={"name": "Renamed Feature"}
    )
    assert update_response.status_code == 200
    assert update_response.json()["data"]["name"] == "Renamed Feature"
    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "feature.updated" and e.target_id == feature_id and e.payload["success"] for e in entries)

    deprecate_response = client.patch(
        f"/api/v1/admin/features/{feature_id}/status", headers=auth_header(token), json={"status": "DEPRECATED"}
    )
    assert deprecate_response.status_code == 200
    assert deprecate_response.json()["data"]["status"] == "DEPRECATED"
    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(
        e.action == "feature.status_changed" and e.target_id == feature_id and e.payload["success"] for e in entries
    )


@pytest.mark.asyncio
async def test_create_feature_rejects_duplicate_key(client):
    _, token = await create_real_admin(roles=["ADMIN"])
    key = f"test.dup.{uuid.uuid4().hex[:8]}"
    first = client.post(
        "/api/v1/admin/features", headers=auth_header(token), json={"key": key, "name": "First", "type": "BOOLEAN"}
    )
    assert first.status_code == 200

    second = client.post(
        "/api/v1/admin/features", headers=auth_header(token), json={"key": key, "name": "Second", "type": "BOOLEAN"}
    )
    # ServiceClient's 409 mapping (Admin Control Plane project fix) — a
    # duplicate-key ConflictException from payment-service must surface as
    # a real 409 here, not a generic 502.
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_deprecated_feature_rejected_on_new_plan_write(client):
    """Proves the admin proxy layer forwards payment-service's own
    validation without a second, potentially-divergent check in
    admin-service — deprecating a feature here must make it unusable in a
    NEW plan write through `/admin/plans`, exercising the real
    cross-service contract end to end."""
    _, token = await create_real_admin(roles=["ADMIN"])
    key = f"test.gonesoon.{uuid.uuid4().hex[:8]}"
    create = client.post(
        "/api/v1/admin/features", headers=auth_header(token), json={"key": key, "name": "Going Away", "type": "BOOLEAN"}
    )
    feature_id = create.json()["data"]["id"]
    client.patch(f"/api/v1/admin/features/{feature_id}/status", headers=auth_header(token), json={"status": "DEPRECATED"})

    domain, leaf = key.split(".", 1)
    response = client.post(
        "/api/v1/admin/plans",
        headers=auth_header(token),
        json={
            "slug": f"usesdeprecated-{uuid.uuid4().hex[:8]}", "name": "Uses Deprecated", "amount": 100,
            "billing_interval": "MONTHLY", "features": {domain: {leaf: True}},
        },
    )
    assert response.status_code == 422
