"""API-layer tests for the frontend-support endpoints:
`GET /api/v1/automation/builder/options`, `POST /api/v1/automation/workflow/analyze`,
`POST /api/v1/automation/test`. Same capability-gate seeding as
`test_workflow_api.py` — this router is mounted behind the same gate.
"""

import uuid

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from sendlo_shared.cache import capability_cache_key, instagram_status_cache_key
from sendlo_shared.security import create_access_token


def _seed_fully_qualified(user_id: uuid.UUID) -> None:
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.set(
        capability_cache_key(str(user_id)),
        '{"email_verified": true, "phone_verified": true, "has_credential": true}',
    )
    client.set(
        instagram_status_cache_key(str(user_id)),
        '{"connected": true, "token_expired": false}',
    )


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    user_id = user_id or uuid.uuid4()
    _seed_fully_qualified(user_id)
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _create_automation(client, headers, **overrides) -> tuple[str, str]:
    body = {
        "instagram_account_id": str(uuid.uuid4()),
        "keyword": "guide",
        "match_type": "CONTAINS",
        "message_template": "hi",
    }
    body.update(overrides)
    response = client.post("/api/v1/automation", json=body, headers=headers)
    data = response.json()["data"]
    return data["id"], body["instagram_account_id"]


# ----------------------------------------------------------------------
# GET /automation/builder/options
# ----------------------------------------------------------------------


def test_builder_options_requires_authentication(client):
    response = client.get("/api/v1/automation/builder/options")
    assert response.status_code == 401


def test_builder_options_returns_expected_shape(client):
    headers = _auth_header()

    response = client.get("/api/v1/automation/builder/options", headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data["step_types"]) == {"SEND_DM", "PUBLIC_REPLY", "HIDE_COMMENT", "WAIT_FOR_MESSAGE", "FOLLOW_GATE"}
    assert set(data["match_types"]) == {"EXACT", "CONTAINS", "STARTS_WITH", "ENDS_WITH", "REGEX", "ANY_COMMENT"}
    assert set(data["button_types"]) == {"web_url", "postback"}
    assert set(data["interaction_types"]) == {"MESSAGE", "POSTBACK"}
    assert "username" in data["supported_variables"]
    assert data["limits"]["max_buttons"] == 3


# ----------------------------------------------------------------------
# POST /automation/workflow/analyze
# ----------------------------------------------------------------------


def test_analyze_valid_workflow_has_no_errors_or_warnings(client):
    headers = _auth_header()

    response = client.post(
        "/api/v1/automation/workflow/analyze",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}]},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is True
    assert data["errors"] == []
    assert data["warnings"] == []
    assert data["estimated_execution"]["step_count"] == 1
    assert data["estimated_execution"]["contains_wait"] is False


def test_analyze_invalid_workflow_reports_errors_not_a_422(client):
    """Unlike publish, /analyze is a preview — invalid input is a normal
    200 response describing what's wrong, not a 422."""
    headers = _auth_header()

    response = client.post(
        "/api/v1/automation/workflow/analyze",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {}}]},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is False
    assert any(e["field"] == "message_template" for e in data["errors"])


def test_analyze_surfaces_lint_warnings_through_the_api(client):
    headers = _auth_header()

    response = client.post(
        "/api/v1/automation/workflow/analyze",
        json={
            "steps": [
                {"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}},
                {"step_order": 1, "step_type": "WAIT_FOR_MESSAGE", "config": {}},
            ]
        },
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is True
    assert any("ends on WAIT_FOR_MESSAGE" in w["message"] for w in data["warnings"])
    assert data["estimated_execution"]["contains_wait"] is True


def test_analyze_empty_steps_is_invalid_with_no_warnings(client):
    headers = _auth_header()

    response = client.post("/api/v1/automation/workflow/analyze", json={"steps": []}, headers=headers)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is False
    assert data["warnings"] == []


# ----------------------------------------------------------------------
# POST /automation/workflow/analyze — template selection
# ----------------------------------------------------------------------


def _create_template(client, headers, content: str = "Hi {{username}}!") -> str:
    response = client.post(
        "/api/v1/message-templates",
        json={"name": "Welcome", "content": content},
        headers=headers,
    )
    return response.json()["data"]["id"]


def test_analyze_valid_with_template_id(client):
    headers = _auth_header()
    template_id = _create_template(client, headers)

    response = client.post(
        "/api/v1/automation/workflow/analyze",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": template_id}}]},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is True
    assert data["errors"] == []


def test_analyze_reports_nonexistent_template_id(client):
    headers = _auth_header()

    response = client.post(
        "/api/v1/automation/workflow/analyze",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(uuid.uuid4())}}]},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is False
    assert any(e["field"] == "template_id" for e in data["errors"])


# ----------------------------------------------------------------------
# POST /automation/test
# ----------------------------------------------------------------------


def test_test_automation_no_match(client):
    headers = _auth_header()

    response = client.post(
        "/api/v1/automation/test",
        json={"instagram_account_id": str(uuid.uuid4()), "comment_text": "totally unrelated"},
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["data"]["matched"] is False


def test_test_automation_matches_and_renders(client):
    headers = _auth_header()
    automation_id, account_id = _create_automation(client, headers, keyword="guide")
    client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "Hi {{username}}"}}]},
        headers=headers,
    )

    response = client.post(
        "/api/v1/automation/test",
        json={
            "instagram_account_id": account_id,
            "comment_text": "send guide please",
            "commenter_username": "a_fan",
        },
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["matched"] is True
    assert data["automation_id"] == automation_id
    assert data["steps"][0]["rendered_message"] == "Hi a_fan"
