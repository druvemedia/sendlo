"""API-layer tests for `/api/v1/webhook*`, run against the real app (real
Postgres/Redis) with the FastAPI lifespan triggered and real HMAC signing —
the one thing not exercised end-to-end here is Meta's servers themselves
(see Milestone 4's note on the same boundary for the Graph API).
"""

import hashlib
import hmac
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app

APP_SECRET = get_settings().meta_app_secret or "test-secret-for-api-tests"
VERIFY_TOKEN = get_settings().meta_verify_token


def _sign(body: bytes) -> str:
    digest = hmac.new(APP_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture(autouse=True)
def _pin_app_secret(monkeypatch):
    """Pin `meta_app_secret` for the lifetime of these tests regardless of
    what's in the environment, so `_sign` above always matches what the
    running app actually verifies against.
    """
    from app import main as main_module

    monkeypatch.setattr(main_module.settings, "meta_app_secret", APP_SECRET)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _unique_comment_id() -> str:
    """Real, persisted rows (this file hits the live DB, not a rollback
    fixture) must not collide across separate test runs — see the
    auth-service email-uniqueness lesson from Milestone 3 for the same
    pattern applied there.
    """
    return f"api-comment-{uuid.uuid4().hex}"


def _payload(comment_id: str) -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": "page-api-test",
                "time": 1700000000,
                "changes": [
                    {
                        "field": "comments",
                        "value": {
                            "id": comment_id,
                            "text": "link",
                            "from": {"id": "commenter-1"},
                            "media": {"id": "media-1"},
                        },
                    }
                ],
            }
        ],
    }


def test_get_webhook_echoes_challenge_on_valid_verification(client):
    response = client.get(
        "/api/v1/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "12345"},
    )
    assert response.status_code == 200
    assert response.text == "12345"
    assert response.headers["content-type"].startswith("text/plain")


def test_get_webhook_rejects_wrong_verify_token(client):
    response = client.get(
        "/api/v1/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
    )
    assert response.status_code == 403


def test_post_webhook_with_valid_signature_stores_event(client):
    """`POST /api/v1/webhook` (same path the GET verification above answers
    on) is the canonical route — Meta's App Dashboard configures one
    callback URL for both verbs.
    """
    body = json.dumps(_payload(_unique_comment_id())).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["events_recorded"] == 1


def test_post_webhook_with_invalid_signature_is_rejected(client):
    body = json.dumps(_payload(_unique_comment_id())).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "Content-Type": "application/json"},
    )

    assert response.status_code == 403


def test_post_webhook_retry_is_deduped(client):
    body = json.dumps(_payload(_unique_comment_id())).encode("utf-8")
    headers = {"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"}

    first = client.post("/api/v1/webhook", content=body, headers=headers)
    second = client.post("/api/v1/webhook", content=body, headers=headers)

    assert first.json()["data"]["events_recorded"] == 1
    assert second.json()["data"]["events_recorded"] == 0


def _message_payload(message_id: str) -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": "page-api-test",
                "time": 1700000000,
                "messaging": [
                    {
                        "sender": {"id": "sender-api-test"},
                        "recipient": {"id": "page-api-test"},
                        "timestamp": 1700000000,
                        "message": {"mid": message_id, "text": "yes please"},
                    }
                ],
            }
        ],
    }


def test_post_webhook_with_valid_signature_stores_message(client):
    body = json.dumps(_message_payload(f"api-mid-{uuid.uuid4().hex}")).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["events_recorded"] == 1


def _postback_payload(postback_mid: str) -> dict:
    return {
        "object": "instagram",
        "entry": [
            {
                "id": "page-api-test",
                "time": 1700000000,
                "messaging": [
                    {
                        "sender": {"id": "sender-api-test"},
                        "recipient": {"id": "page-api-test"},
                        "timestamp": 1700000000,
                        "postback": {
                            "mid": postback_mid,
                            "title": "I've Followed You",
                            "payload": "confirm_follow",
                        },
                    }
                ],
            }
        ],
    }


def test_post_webhook_with_valid_signature_stores_postback(client):
    body = json.dumps(_postback_payload(f"api-postback-mid-{uuid.uuid4().hex}")).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["events_recorded"] == 1


def _whatsapp_payload(wa_message_id: str, *, contact_wa_id: str = "15559998888") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-api-test",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "15550001111", "phone_number_id": "phone-api-test"},
                            "contacts": [{"profile": {"name": "Jane Doe"}, "wa_id": contact_wa_id}],
                            "messages": [
                                {
                                    "from": contact_wa_id,
                                    "id": wa_message_id,
                                    "timestamp": "1700000000",
                                    "type": "text",
                                    "text": {"body": "a secret customer message"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def test_post_webhook_with_valid_signature_stores_whatsapp_message(client):
    body = json.dumps(_whatsapp_payload(f"api-wamid-{uuid.uuid4().hex}")).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["events_recorded"] == 1


def test_post_webhook_with_invalid_signature_rejects_whatsapp_message(client):
    body = json.dumps(_whatsapp_payload(f"api-wamid-bad-{uuid.uuid4().hex}")).encode("utf-8")

    response = client.post(
        "/api/v1/webhook",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "Content-Type": "application/json"},
    )

    assert response.status_code == 403


def test_post_webhook_does_not_log_sensitive_data(client, caplog):
    """Per the explicit requirement: raw body, app secret, signature value,
    message content, and customer phone numbers must never appear in logs —
    only structured, non-sensitive fields (path/user_agent/content_length/
    signature_present) does.
    """
    contact_wa_id = "15559998888"
    message_text = "a secret customer message"
    body = json.dumps(_whatsapp_payload(f"api-wamid-log-{uuid.uuid4().hex}", contact_wa_id=contact_wa_id)).encode(
        "utf-8"
    )
    signature = _sign(body)

    with caplog.at_level("INFO"):
        response = client.post(
            "/api/v1/webhook",
            content=body,
            headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"},
        )
    assert response.status_code == 200

    logged_text = "\n".join(record.getMessage() + str(getattr(record, "__dict__", {})) for record in caplog.records)
    assert APP_SECRET not in logged_text
    assert signature not in logged_text
    assert contact_wa_id not in logged_text
    assert message_text not in logged_text
    assert body.decode("utf-8") not in logged_text


def test_post_webhook_meta_legacy_alias_still_works(client):
    """`/webhook/meta` is a deprecated alias, not a separate implementation —
    this pins that it keeps working for anything still configured against
    the old split-path URL.
    """
    body = json.dumps(_payload(_unique_comment_id())).encode("utf-8")

    response = client.post(
        "/api/v1/webhook/meta",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["events_recorded"] == 1


def test_post_webhook_with_non_ascii_signature_is_rejected_not_a_500(client):
    response = client.post(
        "/api/v1/webhook",
        content=b"{}",
        headers={"X-Hub-Signature-256": "sha256=".encode() + b"\xe9" * 64, "Content-Type": "application/json"},
    )
    assert response.status_code == 403


def test_post_webhook_is_rejected_when_the_app_secret_is_not_configured(client, monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module.settings, "meta_app_secret", "")
    body = json.dumps(_payload(_unique_comment_id())).encode("utf-8")
    forged = "sha256=" + hmac.new(b"", body, hashlib.sha256).hexdigest()
    response = client.post("/api/v1/webhook", content=body, headers={"X-Hub-Signature-256": forged})
    assert response.status_code == 403


def test_get_webhook_rejects_non_ascii_and_missing_verify_token(client):
    for params in (
        {"hub.mode": "subscribe", "hub.verify_token": "é", "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
    ):
        assert client.get("/api/v1/webhook", params=params).status_code == 403
