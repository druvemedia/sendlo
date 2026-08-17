"""API-layer tests for `/api/v1/internal/templates/*` — admin-scoped,
consumed only by admin-service (plan §6a). `test-send` monkeypatches
`aiosmtplib.send` (no real SMTP server in this environment), same
isolation as `test_email_smtp_provider.py`.
"""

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


def test_list_templates_requires_service_credential(client):
    response = client.get("/api/v1/internal/templates")
    assert response.status_code == 401


def test_full_template_lifecycle(client, monkeypatch):
    async def fake_send(message, **kwargs):
        return None

    monkeypatch.setattr("app.providers.email_smtp.aiosmtplib.send", fake_send)

    key = f"api-test-{uuid.uuid4().hex[:8]}"
    headers = _admin_headers()

    create_resp = client.post(
        "/api/v1/internal/templates",
        headers=headers,
        json={
            "notification_key": key, "channel": "EMAIL", "name": "API Test", "category": "SYSTEM",
            "preference_tier": "OPTIONAL",
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    template_id = create_resp.json()["data"]["id"]

    # A fresh test-only `notification_key` has an empty variable allowlist
    # (`app/core/variable_allowlist.py`) — content here is deliberately
    # variable-free; substitution itself is covered by
    # `test_email_renderer.py` and `test_rules_engine_service.py`.
    version_resp = client.post(
        f"/api/v1/internal/templates/{template_id}/versions",
        headers=headers,
        json={"content": {"subject": "Hi there", "blocks": [{"type": "text", "text": "Static content"}]}},
    )
    assert version_resp.status_code == 200, version_resp.text
    version_id = version_resp.json()["data"]["id"]
    assert version_resp.json()["data"]["status"] == "DRAFT"

    publish_resp = client.post(
        f"/api/v1/internal/templates/{template_id}/versions/{version_id}/publish", headers=headers
    )
    assert publish_resp.status_code == 200
    assert publish_resp.json()["data"]["status"] == "PUBLISHED"

    preview_resp = client.post(
        f"/api/v1/internal/templates/{template_id}/preview", headers=headers,
        json={"version_id": None, "variables": {}},
    )
    assert preview_resp.status_code == 200
    assert preview_resp.json()["data"]["subject"] == "Hi there"

    test_send_resp = client.post(
        f"/api/v1/internal/templates/{template_id}/test-send", headers=headers,
        json={"to_email": "admin@example.com", "variables": {"name": "Ada"}},
    )
    assert test_send_resp.status_code == 200
    assert test_send_resp.json()["data"]["status"] == "SENT"

    rollback_resp = client.post(
        f"/api/v1/internal/templates/{template_id}/versions/{version_id}/rollback", headers=headers
    )
    assert rollback_resp.status_code == 200
    assert rollback_resp.json()["data"]["version_number"] == 2
    assert rollback_resp.json()["data"]["status"] == "PUBLISHED"


def test_create_version_with_unknown_variable_returns_422(client):
    headers = _admin_headers()
    key = f"api-test-bad-{uuid.uuid4().hex[:8]}"
    create_resp = client.post(
        "/api/v1/internal/templates", headers=headers,
        json={
            "notification_key": key, "channel": "EMAIL", "name": "Bad", "category": "SYSTEM",
            "preference_tier": "OPTIONAL",
        },
    )
    template_id = create_resp.json()["data"]["id"]

    response = client.post(
        f"/api/v1/internal/templates/{template_id}/versions", headers=headers,
        json={"content": {"subject": "Hi {{totally_unknown_var}}", "blocks": []}},
    )
    assert response.status_code == 422
