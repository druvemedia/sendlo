"""API-layer tests for `/api/v1/admin/notifications/*` — proxies to
notification-service's real `/api/v1/internal/{templates,rules,deliveries}`
over the Docker network (Notification Platform project, Gate 2), same
pattern as `test_payments_api.py`/`test_usage_api.py`.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_list_templates_requires_notifications_read_permission(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no notifications.read

    response = client.get("/api/v1/admin/notifications/templates", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_template_requires_notifications_write_permission(client):
    _, token = await create_real_admin(roles=["SUPPORT"])  # notifications.read only

    response = client.post(
        "/api/v1/admin/notifications/templates",
        headers=auth_header(token),
        json={
            "notification_key": f"rbac-test-{uuid.uuid4().hex[:8]}", "channel": "EMAIL", "name": "x",
            "category": "SYSTEM", "preference_tier": "OPTIONAL",
        },
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_templates_includes_the_seeded_workflow_failed_template(client):
    """Confirms the Gate 2 migration's seed data (`f3a1c8e2b479`) is
    reachable end-to-end through the real admin-service -> notification-
    service proxy path, not just present in notification-service's own DB."""
    _, token = await create_real_admin(roles=["FINANCE"])  # has notifications.read

    response = client.get(
        "/api/v1/admin/notifications/templates", headers=auth_header(token), params={"page_size": 100}
    )

    assert response.status_code == 200
    keys = {item["notification_key"] for item in response.json()["data"]}
    assert "workflow_failed" in keys


@pytest.mark.asyncio
async def test_full_template_lifecycle_via_admin_proxy_is_audited(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])  # has notifications.write
    key = f"admin-proxy-test-{uuid.uuid4().hex[:8]}"

    create_resp = client.post(
        "/api/v1/admin/notifications/templates", headers=auth_header(token),
        json={"notification_key": key, "channel": "EMAIL", "name": "Proxy Test", "category": "SYSTEM", "preference_tier": "OPTIONAL"},
    )
    assert create_resp.status_code == 200, create_resp.text
    template_id = create_resp.json()["data"]["id"]

    version_resp = client.post(
        f"/api/v1/admin/notifications/templates/{template_id}/versions", headers=auth_header(token),
        json={"content": {"subject": "Hi", "blocks": []}},
    )
    assert version_resp.status_code == 200
    version_id = version_resp.json()["data"]["id"]

    publish_resp = client.post(
        f"/api/v1/admin/notifications/templates/{template_id}/versions/{version_id}/publish",
        headers=auth_header(token),
    )
    assert publish_resp.status_code == 200
    assert publish_resp.json()["data"]["status"] == "PUBLISHED"

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import get_settings
    from app.repositories.audit_log_repository import AuditLogRepository

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=50)
    await engine.dispose()

    actions = {e.action for e in entries if e.admin_user_id == admin_user.id}
    assert "notification_template.created" in actions
    assert "notification_template.version_created" in actions
    assert "notification_template.version_published" in actions


@pytest.mark.asyncio
async def test_list_rules_includes_the_seeded_workflow_failed_rule(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get(
        "/api/v1/admin/notifications/rules", headers=auth_header(token), params={"page_size": 100}
    )

    assert response.status_code == 200
    keys = {item["notification_key"] for item in response.json()["data"]}
    assert "workflow_failed" in keys
