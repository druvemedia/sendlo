"""API-layer tests for `/api/v1/internal/rules/*` (plan §6a)."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app

settings = get_settings()


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": str(uuid.uuid4()),
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_rules_requires_service_credential(client):
    response = client.get("/api/v1/internal/rules")
    assert response.status_code == 401


def test_create_get_and_update_rule(client):
    headers = _admin_headers()
    key = f"api-rule-{uuid.uuid4().hex[:8]}"

    create_resp = client.post(
        "/api/v1/internal/rules", headers=headers,
        json={
            "notification_key": key, "trigger_type": "EVENT", "trigger_source": "workflow_step.failed",
            "channels": ["EMAIL"],
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    rule_id = create_resp.json()["data"]["id"]
    assert create_resp.json()["data"]["enabled"] is True

    get_resp = client.get(f"/api/v1/internal/rules/{rule_id}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["data"]["notification_key"] == key

    update_resp = client.patch(f"/api/v1/internal/rules/{rule_id}", headers=headers, json={"enabled": False})
    assert update_resp.status_code == 200
    assert update_resp.json()["data"]["enabled"] is False


def test_create_rule_with_invalid_trigger_type_returns_422(client):
    response = client.post(
        "/api/v1/internal/rules", headers=_admin_headers(),
        json={"notification_key": "x", "trigger_type": "NOT_REAL", "trigger_source": "x", "channels": ["EMAIL"]},
    )
    assert response.status_code == 422


def test_list_rules_filters_by_trigger_type(client):
    """Gate 8 — the "Scheduled notifications" admin view is this same list
    filtered to `trigger_type=SCHEDULED_CHECK`."""
    headers = _admin_headers()
    key = f"api-rule-scheduled-{uuid.uuid4().hex[:8]}"
    create_resp = client.post(
        "/api/v1/internal/rules", headers=headers,
        json={
            "notification_key": key, "trigger_type": "SCHEDULED_CHECK", "trigger_source": "usage_threshold_reached",
            "channels": ["EMAIL"],
        },
    )
    assert create_resp.status_code == 200, create_resp.text

    response = client.get(
        "/api/v1/internal/rules", headers=headers, params={"trigger_type": "SCHEDULED_CHECK", "page_size": 200}
    )

    assert response.status_code == 200
    keys = {item["notification_key"] for item in response.json()["data"]}
    assert key in keys
    assert all(item["trigger_type"] == "SCHEDULED_CHECK" for item in response.json()["data"])


def test_list_rules_with_invalid_trigger_type_returns_422(client):
    response = client.get(
        "/api/v1/internal/rules", headers=_admin_headers(), params={"trigger_type": "NOT_REAL"}
    )
    assert response.status_code == 422
