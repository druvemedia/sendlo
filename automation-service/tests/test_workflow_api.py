"""API-layer tests for `/api/v1/automation/{automation_id}/workflow`, run
against the real app (real Postgres, real RabbitMQ) with the FastAPI
lifespan triggered. Same capability-gate seeding as `test_automation_api.py`
— this router is mounted behind the same gate.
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


def _create_automation(client, headers) -> str:
    response = client.post(
        "/api/v1/automation",
        json={
            "instagram_account_id": str(uuid.uuid4()),
            "keyword": "guide",
            "match_type": "CONTAINS",
            "message_template": "hi",
        },
        headers=headers,
    )
    return response.json()["data"]["id"]


def _steps_payload(**overrides) -> dict:
    payload = {
        "steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}}]
    }
    payload.update(overrides)
    return payload


def test_publish_requires_authentication(client):
    response = client.post(f"/api/v1/automation/{uuid.uuid4()}/workflow", json=_steps_payload())
    assert response.status_code == 401


def test_publish_and_get(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    publish_response = client.post(
        f"/api/v1/automation/{automation_id}/workflow", json=_steps_payload(), headers=headers
    )
    assert publish_response.status_code == 201
    data = publish_response.json()["data"]
    assert data["version"] == 1
    assert data["status"] == "ACTIVE"
    assert len(data["steps"]) == 1

    get_response = client.get(f"/api/v1/automation/{automation_id}/workflow", headers=headers)
    assert get_response.status_code == 200
    assert get_response.json()["data"]["version"] == 1


def test_get_returns_404_when_never_published(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.get(f"/api/v1/automation/{automation_id}/workflow", headers=headers)
    assert response.status_code == 404


def test_publish_rejects_empty_steps(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow", json={"steps": []}, headers=headers
    )
    assert response.status_code == 422


def test_publish_rejects_send_dm_missing_message_template(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {}}]},
        headers=headers,
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert any(e["field"] == "message_template" for e in errors)


def test_publish_rejects_more_than_three_buttons(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    buttons = [{"type": "postback", "title": f"Opt {i}", "payload": f"opt_{i}"} for i in range(4)]

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={
            "steps": [
                {
                    "step_order": 0,
                    "step_type": "SEND_DM",
                    "config": {"message_template": "Pick one", "buttons": buttons},
                }
            ]
        },
        headers=headers,
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert any("Maximum 3 buttons" in e["message"] for e in errors)


def test_publish_accepts_valid_buttons(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    buttons = [{"type": "postback", "title": "I've Followed You", "payload": "confirm_follow"}]

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={
            "steps": [
                {
                    "step_order": 0,
                    "step_type": "SEND_DM",
                    "config": {"message_template": "Follow us!", "buttons": buttons},
                }
            ]
        },
        headers=headers,
    )

    assert response.status_code == 201


def test_second_publish_increments_version(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    client.post(f"/api/v1/automation/{automation_id}/workflow", json=_steps_payload(), headers=headers)
    second = client.post(
        f"/api/v1/automation/{automation_id}/workflow", json=_steps_payload(), headers=headers
    )

    assert second.json()["data"]["version"] == 2


def test_cannot_publish_to_another_users_automation(client):
    owner_headers = _auth_header()
    automation_id = _create_automation(client, owner_headers)

    other_headers = _auth_header()
    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow", json=_steps_payload(), headers=other_headers
    )
    assert response.status_code == 404


def test_accepts_public_reply_step_type(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "PUBLIC_REPLY", "config": {"message_template": "Thanks!"}}]},
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["data"]["steps"][0]["step_type"] == "PUBLIC_REPLY"


def test_accepts_wait_for_message_step_type(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={
            "steps": [
                {"step_order": 0, "step_type": "SEND_DM", "config": {"message_template": "hi"}},
                {"step_order": 1, "step_type": "WAIT_FOR_MESSAGE", "config": {"timeout_hours": 12}},
            ]
        },
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["data"]["steps"][1]["step_type"] == "WAIT_FOR_MESSAGE"


def test_accepts_hide_comment_step_type_with_empty_config(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "HIDE_COMMENT", "config": {}}]},
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["data"]["steps"][0]["step_type"] == "HIDE_COMMENT"


# ----------------------------------------------------------------------
# Template selection ("use existing template" vs. custom message)
# ----------------------------------------------------------------------


def _create_template(client, headers, content: str = "Hi {{username}}!") -> str:
    response = client.post(
        "/api/v1/message-templates",
        json={"name": "Welcome", "content": content},
        headers=headers,
    )
    return response.json()["data"]["id"]


def test_publish_with_template_id_materializes_message_template(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    template_id = _create_template(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": template_id}}]},
        headers=headers,
    )

    assert response.status_code == 201
    step_config = response.json()["data"]["steps"][0]["config"]
    assert step_config["message_template"] == "Hi {{username}}!"
    assert step_config["template_id"] == template_id


def test_publish_with_template_id_for_public_reply(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    template_id = _create_template(client, headers, content="Thanks {{username}}!")

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "PUBLIC_REPLY", "config": {"template_id": template_id}}]},
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["data"]["steps"][0]["config"]["message_template"] == "Thanks {{username}}!"


def test_publish_rejects_nonexistent_template_id(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": str(uuid.uuid4())}}]},
        headers=headers,
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert any(e["field"] == "template_id" for e in errors)


def test_publish_rejects_other_users_template_id(client):
    owner_headers = _auth_header()
    other_headers = _auth_header()
    automation_id = _create_automation(client, other_headers)
    template_id = _create_template(client, owner_headers)

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": template_id}}]},
        headers=other_headers,
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert any(e["field"] == "template_id" for e in errors)


def test_send_dm_buttons_still_work_alongside_a_template(client):
    """`MessageTemplate` has no buttons of its own — buttons stay a pure
    step-level concern, settable regardless of whether the message comes
    from a template or custom text."""
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    template_id = _create_template(client, headers)
    buttons = [{"type": "postback", "title": "Yes please", "payload": "confirm"}]

    response = client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={
            "steps": [
                {
                    "step_order": 0,
                    "step_type": "SEND_DM",
                    "config": {"template_id": template_id, "buttons": buttons},
                }
            ]
        },
        headers=headers,
    )

    assert response.status_code == 201
    config = response.json()["data"]["steps"][0]["config"]
    assert config["buttons"] == buttons
    assert config["message_template"] == "Hi {{username}}!"


def test_published_workflow_is_unaffected_by_later_template_edits(client):
    headers = _auth_header()
    automation_id = _create_automation(client, headers)
    template_id = _create_template(client, headers, content="original text")

    client.post(
        f"/api/v1/automation/{automation_id}/workflow",
        json={"steps": [{"step_order": 0, "step_type": "SEND_DM", "config": {"template_id": template_id}}]},
        headers=headers,
    )

    client.patch(f"/api/v1/message-templates/{template_id}", json={"content": "edited text"}, headers=headers)

    get_response = client.get(f"/api/v1/automation/{automation_id}/workflow", headers=headers)
    assert get_response.json()["data"]["steps"][0]["config"]["message_template"] == "original text"
