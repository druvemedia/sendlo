"""API-layer tests for `/api/v1/internal/campaigns/*` (plan §5/H2, Gate 7).
Uses `ad_hoc_content` throughout (self-contained — no template needs to
exist beforehand) rather than a real `notification_key`, matching this
router's other test files' preference for the simplest valid request per
test.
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


def _create_payload(**overrides) -> dict:
    defaults = dict(
        name="API Test Campaign", created_by=str(uuid.uuid4()), channels=["EMAIL"],
        segment_filter={"plan_id": str(uuid.uuid4())}, resolved_recipient_ids=[str(uuid.uuid4())],
        audience_estimate=1, idempotency_key=f"idem-{uuid.uuid4()}",
        ad_hoc_content={"EMAIL": {"subject": "Hello", "blocks": []}}, preference_tier="OPTIONAL",
    )
    defaults.update(overrides)
    return defaults


def test_create_campaign_requires_service_credential(client):
    response = client.post("/api/v1/internal/campaigns", json=_create_payload())
    assert response.status_code == 401


def test_create_campaign_succeeds(client):
    response = client.post("/api/v1/internal/campaigns", headers=_admin_headers(), json=_create_payload())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "DRAFT"
    assert data["notification_key"].startswith("campaign_adhoc_")


def test_create_campaign_duplicate_idempotency_key_returns_the_same_campaign(client):
    headers = _admin_headers()
    payload = _create_payload()

    first = client.post("/api/v1/internal/campaigns", headers=headers, json=payload)
    second = client.post("/api/v1/internal/campaigns", headers=headers, json=payload)

    assert first.json()["data"]["id"] == second.json()["data"]["id"]


def test_get_campaign_returns_status_counts(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]

    response = client.get(f"/api/v1/internal/campaigns/{created['id']}", headers=headers)

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["campaign"]["id"] == created["id"]
    assert isinstance(body["status_counts"], dict)


def test_list_campaigns_returns_created_campaign(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]

    response = client.get("/api/v1/internal/campaigns", headers=headers, params={"page_size": 100})

    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert created["id"] in ids


def test_send_campaign_transitions_to_sending(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]

    response = client.post(f"/api/v1/internal/campaigns/{created['id']}/send", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "SENDING"


def test_send_campaign_twice_conflicts(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]
    client.post(f"/api/v1/internal/campaigns/{created['id']}/send", headers=headers)

    response = client.post(f"/api/v1/internal/campaigns/{created['id']}/send", headers=headers)

    assert response.status_code == 409


def test_cancel_campaign_from_draft(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]

    response = client.post(f"/api/v1/internal/campaigns/{created['id']}/cancel", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "CANCELLED"


def test_cancel_campaign_after_send_still_allowed(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]
    client.post(f"/api/v1/internal/campaigns/{created['id']}/send", headers=headers)

    response = client.post(f"/api/v1/internal/campaigns/{created['id']}/cancel", headers=headers)

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "CANCELLED"


def test_cancel_campaign_after_cancel_conflicts(client):
    headers = _admin_headers()
    created = client.post("/api/v1/internal/campaigns", headers=headers, json=_create_payload()).json()["data"]
    client.post(f"/api/v1/internal/campaigns/{created['id']}/cancel", headers=headers)

    response = client.post(f"/api/v1/internal/campaigns/{created['id']}/cancel", headers=headers)

    assert response.status_code == 409


def test_create_campaign_rejects_both_notification_key_and_ad_hoc_content(client):
    payload = _create_payload(notification_key="workflow_failed")
    response = client.post("/api/v1/internal/campaigns", headers=_admin_headers(), json=payload)
    assert response.status_code == 422


def test_create_campaign_rejects_empty_audience(client):
    payload = _create_payload(resolved_recipient_ids=[])
    response = client.post("/api/v1/internal/campaigns", headers=_admin_headers(), json=payload)
    assert response.status_code == 422
