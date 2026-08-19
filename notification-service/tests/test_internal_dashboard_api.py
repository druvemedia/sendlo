"""API-layer tests for `/api/v1/internal/dashboard/*` (Gate 8) — admin
dashboard overview, channel stats, and provider/worker health. All three
are pure aggregation, so these tests assert response SHAPE (every enum key
present, booleans for provider config, no secrets) rather than exact
platform-wide counts, which other test runs sharing this DB could also be
contributing to.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.models.enums import Channel, CampaignStatus, DeliveryStatus, TriggerType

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


def test_dashboard_routes_require_service_credential(client):
    for path in ("/api/v1/internal/dashboard/overview", "/api/v1/internal/dashboard/channels", "/api/v1/internal/dashboard/health"):
        assert client.get(path).status_code == 401


def test_overview_reports_every_enum_value(client):
    response = client.get("/api/v1/internal/dashboard/overview", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data["rules_by_trigger_type"].keys()) == {t.value for t in TriggerType}
    assert set(data["templates_by_channel"].keys()) == {c.value for c in Channel}
    assert set(data["campaigns_by_status"].keys()) == {s.value for s in CampaignStatus}
    assert set(data["deliveries_by_status"].keys()) == {s.value for s in DeliveryStatus}


def test_channel_stats_returns_a_breakdown_list(client):
    response = client.get("/api/v1/internal/dashboard/channels", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert isinstance(data["breakdown"], list)
    for entry in data["breakdown"]:
        assert entry["channel"] in {c.value for c in Channel}
        assert isinstance(entry["count"], int)


def test_health_reports_provider_booleans_never_secrets(client):
    response = client.get("/api/v1/internal/dashboard/health", headers=_admin_headers())

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data["providers_configured"].keys()) == {"email", "ios", "android", "web"}
    for configured in data["providers_configured"].values():
        assert isinstance(configured, bool)
    assert isinstance(data["pending_deliveries"], int)
    assert isinstance(data["failed_deliveries"], int)
    assert isinstance(data["overdue_scheduled_campaigns"], int)
    # No credential/key material anywhere in the payload — the whole point
    # of `is_configured()` being a boolean.
    serialized = str(data)
    for forbidden in ("apns_auth_key_content", "fcm_service_account_json", "vapid_private_key", "smtp_password"):
        assert forbidden not in serialized
