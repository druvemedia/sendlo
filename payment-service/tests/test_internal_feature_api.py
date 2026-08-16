"""API-layer tests for `/api/v1/internal/features/*` — admin-scoped feature
catalog authoring, consumed only by admin-service. Same credential-gating
convention as `test_internal_plan_api.py`.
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
        "X-Admin-User-ID": "admin-test",
    }


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_list_features_requires_service_credential(client):
    response = client.get("/api/v1/internal/features")
    assert response.status_code == 401


def test_list_features_includes_seeded_follow_gate(client):
    response = client.get("/api/v1/internal/features", headers=_admin_headers())
    assert response.status_code == 200
    keys = {f["key"] for f in response.json()["data"]}
    assert "workflow.follow_gate" in keys


def test_create_feature(client):
    key = f"test.feature.{uuid.uuid4().hex[:8]}"
    response = client.post(
        "/api/v1/internal/features",
        headers=_admin_headers(),
        json={"key": key, "name": "Test Feature", "type": "BOOLEAN", "default_value": False},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["key"] == key
    assert data["status"] == "ACTIVE"


def test_create_feature_rejects_duplicate_key(client):
    key = f"dup.feature.{uuid.uuid4().hex[:8]}"
    first = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": key, "name": "First", "type": "BOOLEAN"},
    )
    assert first.status_code == 200

    second = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": key, "name": "Second", "type": "BOOLEAN"},
    )
    assert second.status_code == 409


def test_update_feature_rejects_key_field(client):
    create = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": f"upd.feature.{uuid.uuid4().hex[:8]}", "name": "Updatable", "type": "BOOLEAN"},
    )
    feature_id = create.json()["data"]["id"]

    response = client.patch(
        f"/api/v1/internal/features/{feature_id}", headers=_admin_headers(), json={"key": "not-editable"}
    )
    assert response.status_code == 422


def test_update_feature_name(client):
    create = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": f"rename.feature.{uuid.uuid4().hex[:8]}", "name": "Old Name", "type": "BOOLEAN"},
    )
    feature_id = create.json()["data"]["id"]

    response = client.patch(
        f"/api/v1/internal/features/{feature_id}", headers=_admin_headers(), json={"name": "New Name"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["name"] == "New Name"


def test_deprecate_then_reactivate_feature(client):
    create = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": f"deprecate.feature.{uuid.uuid4().hex[:8]}", "name": "Deprecatable", "type": "BOOLEAN"},
    )
    feature_id = create.json()["data"]["id"]

    deprecated = client.patch(
        f"/api/v1/internal/features/{feature_id}/status", headers=_admin_headers(), json={"status": "DEPRECATED"}
    )
    assert deprecated.status_code == 200
    assert deprecated.json()["data"]["status"] == "DEPRECATED"

    reactivated = client.patch(
        f"/api/v1/internal/features/{feature_id}/status", headers=_admin_headers(), json={"status": "ACTIVE"}
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["data"]["status"] == "ACTIVE"


def test_deprecated_feature_key_rejected_on_new_plan_write(client):
    """A DEPRECATED key is rejected on new writes (plans.py's own feature
    validation reads the catalog's active keys) — the safe substitute for
    a hard delete."""
    key = f"gone.feature.{uuid.uuid4().hex[:8]}"
    create = client.post(
        "/api/v1/internal/features", headers=_admin_headers(),
        json={"key": key, "name": "Going Away", "type": "BOOLEAN"},
    )
    feature_id = create.json()["data"]["id"]
    client.patch(f"/api/v1/internal/features/{feature_id}/status", headers=_admin_headers(), json={"status": "DEPRECATED"})

    response = client.post(
        "/api/v1/internal/plans",
        headers=_admin_headers(),
        json={
            "slug": f"usesdeprecated-{uuid.uuid4().hex[:8]}", "name": "Uses Deprecated", "amount": 100,
            "billing_interval": "MONTHLY", "features": {key.split(".", 1)[0]: {key.split(".", 1)[1]: True}},
        },
    )
    assert response.status_code == 422
