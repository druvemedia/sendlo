"""API-layer tests for Gate 8's admin dashboard/analytics/health and
user-visibility routes under `/api/v1/admin/notifications/*` — thin
`notifications.read`-gated proxies to notification-service's real
`/api/v1/internal/{dashboard,users}` over the Docker network, same
real-integration-test pattern as `test_notifications_api.py`.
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


# ----------------------------------------------------------------------
# RBAC
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dashboard_overview_requires_notifications_read(client):
    _, token = await create_real_admin(roles=["ANALYST"])  # no notifications.read

    response = client.get("/api/v1/admin/notifications/dashboard/overview", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_dashboard_health_requires_notifications_read(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/notifications/dashboard/health", headers=auth_header(token))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_user_device_tokens_requires_notifications_read(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get(
        f"/api/v1/admin/notifications/users/{uuid.uuid4()}/device-tokens", headers=auth_header(token)
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_notification_audit_logs_requires_notifications_read(client):
    _, token = await create_real_admin(roles=["ANALYST"])

    response = client.get("/api/v1/admin/notifications/audit-logs", headers=auth_header(token))

    assert response.status_code == 403


# ----------------------------------------------------------------------
# Dashboard / analytics / health
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_dashboard_overview_returns_grouped_counts(client):
    _, token = await create_real_admin(roles=["FINANCE"])  # has notifications.read

    response = client.get("/api/v1/admin/notifications/dashboard/overview", headers=auth_header(token))

    assert response.status_code == 200
    data = response.json()["data"]
    for key in ("rules_by_trigger_type", "templates_by_channel", "campaigns_by_status", "deliveries_by_status"):
        assert isinstance(data[key], dict)


@pytest.mark.asyncio
async def test_dashboard_channel_stats_returns_a_breakdown(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get("/api/v1/admin/notifications/dashboard/channels", headers=auth_header(token))

    assert response.status_code == 200
    assert isinstance(response.json()["data"]["breakdown"], list)


@pytest.mark.asyncio
async def test_dashboard_health_never_exposes_provider_secrets(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get("/api/v1/admin/notifications/dashboard/health", headers=auth_header(token))

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data["providers_configured"].keys()) == {"email", "ios", "android", "web"}
    assert all(isinstance(v, bool) for v in data["providers_configured"].values())
    for forbidden in ("apns_auth_key_content", "fcm_service_account_json", "vapid_private_key", "smtp_password"):
        assert forbidden not in response.text


# ----------------------------------------------------------------------
# User preference / device-token visibility
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_user_preferences_returns_defaults_for_a_never_seen_user(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get(
        f"/api/v1/admin/notifications/users/{uuid.uuid4()}/preferences", headers=auth_header(token)
    )

    assert response.status_code == 200
    assert response.json()["data"]["marketing_opt_in"] is False


@pytest.mark.asyncio
async def test_list_user_device_tokens_never_exposes_credential(client):
    _, token = await create_real_admin(roles=["FINANCE"])

    response = client.get(
        f"/api/v1/admin/notifications/users/{uuid.uuid4()}/device-tokens", headers=auth_header(token)
    )

    assert response.status_code == 200
    assert isinstance(response.json()["data"], list)
    for item in response.json()["data"]:
        assert "credential" not in item


# ----------------------------------------------------------------------
# Rules / deliveries filter extensions (Gate 8)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_list_rules_filters_by_trigger_type(client):
    _, token = await create_real_admin(roles=["ADMIN"])  # has notifications.write (+ .read)
    key = f"admin-proxy-scheduled-{uuid.uuid4().hex[:8]}"
    create_resp = client.post(
        "/api/v1/admin/notifications/rules", headers=auth_header(token),
        json={
            "notification_key": key, "trigger_type": "SCHEDULED_CHECK", "trigger_source": "usage_threshold_reached",
            "channels": ["EMAIL"],
        },
    )
    assert create_resp.status_code == 200, create_resp.text

    response = client.get(
        "/api/v1/admin/notifications/rules", headers=auth_header(token),
        params={"trigger_type": "SCHEDULED_CHECK", "page_size": 100},
    )

    assert response.status_code == 200
    keys = {item["notification_key"] for item in response.json()["data"]}
    assert key in keys


# ----------------------------------------------------------------------
# Notification-scoped audit logs (Gate 8) — distinct from the generic
# `audit_logs.read`-gated `/admin/audit-logs` route.
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_notification_audit_logs_only_includes_notification_domain_actions(client):
    admin_user, token = await create_real_admin(roles=["ADMIN"])
    key = f"admin-proxy-audit-{uuid.uuid4().hex[:8]}"
    create_resp = client.post(
        "/api/v1/admin/notifications/templates", headers=auth_header(token),
        json={
            "notification_key": key, "channel": "EMAIL", "name": "Audit Test", "category": "PRODUCT",
            "preference_tier": "OPTIONAL",
        },
    )
    assert create_resp.status_code == 200, create_resp.text

    response = client.get(
        "/api/v1/admin/notifications/audit-logs", headers=auth_header(token), params={"page_size": 100}
    )

    assert response.status_code == 200
    target_types = {item["target_type"] for item in response.json()["data"]}
    assert target_types <= {
        "notification_template", "notification_rule", "notification_delivery", "notification_campaign",
    }
    own_actions = {item["action"] for item in response.json()["data"] if item["admin_user_id"] == str(admin_user.id)}
    assert "notification_template.created" in own_actions
