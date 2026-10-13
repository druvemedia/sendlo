"""API-layer tests for `/api/v1/auth/apple/*`, against the real app (real
Postgres/Redis/RabbitMQ, FastAPI lifespan triggered) — same tiering as
`test_auth_api.py`. Only Apple's HTTP endpoints are `respx`-mocked, with
locally generated keys (`apple_test_utils.py`).

The running app's settings singleton ships with Apple disabled; tests that
need it enabled flip the flag (and supply test-only Apple config) on that
singleton via `monkeypatch`, which restores it afterwards.
"""

import uuid

import httpx
import pytest
import redis as sync_redis
import respx
from fastapi.testclient import TestClient

from app.core import external_clients
from app.core.config import get_settings
from app.main import app
from app.services.email_sender import EmailSender
from tests.apple_test_utils import (
    CLIENT_ID,
    CLIENT_SECRET_KEY_PEM,
    KEY_ID,
    TEAM_ID,
    mock_apple,
    new_nonce,
    sign_identity_token,
    unique_sub,
)

APPLE_ROUTES = ["/api/v1/auth/apple/callback", "/api/v1/auth/apple/link", "/api/v1/auth/apple/unlink"]


@pytest.fixture(autouse=True)
def _reset_redis():
    sync_redis.Redis.from_url(get_settings().redis_url).flushdb()
    yield


@pytest.fixture(autouse=True)
def _no_real_email(monkeypatch):
    async def _noop(self, **kwargs):
        return None

    monkeypatch.setattr(EmailSender, "send_security_notice", _noop)
    monkeypatch.setattr(EmailSender, "send_otp_email", _noop)


@pytest.fixture
def apple_enabled(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "apple_sign_in_enabled", True)
    monkeypatch.setattr(settings, "apple_team_id", TEAM_ID)
    monkeypatch.setattr(settings, "apple_key_id", KEY_ID)
    monkeypatch.setattr(settings, "apple_client_ids", CLIENT_ID)
    monkeypatch.setattr(settings, "apple_private_key", CLIENT_SECRET_KEY_PEM)
    # The app lifespan (run per TestClient) closes the singleton's HTTP
    # client on shutdown; give each test a fresh one, and a cold key cache.
    apple = external_clients.apple_identity_client
    monkeypatch.setattr(apple, "_http", httpx.AsyncClient(timeout=10.0))
    monkeypatch.setattr(apple, "_keys", {})
    monkeypatch.setattr(apple, "_keys_fetched_at", None)
    monkeypatch.setattr(apple, "_last_fetch_attempt_at", None)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _email() -> str:
    return f"apple-api-{uuid.uuid4().hex[:10]}@example.com"


def _callback_body(apple_sub: str, *, email: str | None = None, **extra) -> dict:
    nonce = new_nonce()
    body = {
        "identity_token": sign_identity_token(sub=apple_sub, raw_nonce=nonce, email=email or _email()),
        "authorization_code": "auth-code",
        "raw_nonce": nonce,
        "full_name": {"given_name": "Ada", "family_name": "Lovelace"},
        "device_id": "device-1",
        "device_name": "iPhone",
    }
    body.update(extra)
    return body


# ------------------------------------------------------------------
# Feature flag off (the default)
# ------------------------------------------------------------------
@pytest.mark.parametrize("path", APPLE_ROUTES)
def test_apple_routes_are_404_when_disabled(client, path):
    response = client.post(path, json={})
    unknown = client.post("/api/v1/auth/apple/definitely-not-a-route", json={})

    assert response.status_code == 404
    assert response.json() == unknown.json() | {"metadata": response.json()["metadata"]}


# ------------------------------------------------------------------
# Callback
# ------------------------------------------------------------------
@respx.mock
def test_callback_creates_account_and_returns_standard_token_envelope(client, apple_enabled):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    email = _email()

    response = client.post("/api/v1/auth/apple/callback", json=_callback_body(sub, email=email))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert set(body["data"]) == {"access_token", "refresh_token", "token_type", "expires_in"}
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {body['data']['access_token']}"})
    assert me.status_code == 200
    profile = me.json()["data"]
    assert profile["email"] == email
    assert profile["name"] == "Ada Lovelace"
    assert profile["apple_linked"] is True
    assert profile["google_linked"] is False
    assert profile["phone_verified"] is False

    sessions = client.get("/api/v1/auth/sessions", headers={"Authorization": f"Bearer {body['data']['access_token']}"})
    assert sessions.json()["data"][0]["login_method"] == "APPLE"

    refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": body["data"]["refresh_token"]})
    assert refreshed.status_code == 200


@respx.mock
@pytest.mark.parametrize("field", ["sub", "email", "email_verified", "user_id"])
def test_callback_rejects_client_supplied_identity_fields(client, apple_enabled, field):
    mock_apple(respx.mock, sub=unique_sub())
    body = _callback_body(unique_sub())
    body[field] = "attacker-value"

    response = client.post("/api/v1/auth/apple/callback", json=body)

    assert response.status_code == 422


@respx.mock
def test_callback_invalid_token_is_generic_401(client, apple_enabled):
    mock_apple(respx.mock, sub=unique_sub())
    body = _callback_body(unique_sub())
    body["raw_nonce"] = new_nonce()  # mismatched nonce

    response = client.post("/api/v1/auth/apple/callback", json=body)

    assert response.status_code == 401
    assert response.json()["message"] == "Invalid Apple credential"
    assert response.json()["errors"][0]["code"] == "INVALID_APPLE_CREDENTIAL"
    assert body["identity_token"] not in response.text


@respx.mock
def test_callback_replay_is_rejected(client, apple_enabled):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    body = _callback_body(sub)

    assert client.post("/api/v1/auth/apple/callback", json=body).status_code == 200
    replay = client.post("/api/v1/auth/apple/callback", json=body)

    assert replay.status_code == 401
    assert replay.json()["errors"][0]["code"] == "INVALID_APPLE_CREDENTIAL"


@respx.mock
def test_callback_email_conflict_is_409_account_link_required(client, apple_enabled):
    first_sub = unique_sub()
    mock_apple(respx.mock, sub=first_sub)
    email = _email()
    assert client.post("/api/v1/auth/apple/callback", json=_callback_body(first_sub, email=email)).status_code == 200

    second_sub = unique_sub()
    mock_apple(respx.mock, sub=second_sub)
    response = client.post("/api/v1/auth/apple/callback", json=_callback_body(second_sub, email=email))

    assert response.status_code == 409
    assert response.json()["errors"][0]["code"] == "ACCOUNT_LINK_REQUIRED"


@respx.mock
def test_callback_missing_email_for_new_user_is_422(client, apple_enabled):
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    nonce = new_nonce()
    body = {
        "identity_token": sign_identity_token(sub=sub, raw_nonce=nonce, email=None),
        "authorization_code": "c",
        "raw_nonce": nonce,
    }

    response = client.post("/api/v1/auth/apple/callback", json=body)

    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "APPLE_EMAIL_REQUIRED"


# ------------------------------------------------------------------
# Link / unlink
# ------------------------------------------------------------------
@respx.mock
def test_link_requires_auth_and_maps_failures_to_403(client, apple_enabled):
    mock_apple(respx.mock, sub=unique_sub())
    nonce = new_nonce()
    body = {"identity_token": sign_identity_token(sub=unique_sub(), raw_nonce=nonce), "authorization_code": "c",
            "raw_nonce": nonce}

    assert client.post("/api/v1/auth/apple/link", json=body).status_code == 401  # no bearer token

    # An Apple-only account (no password) on a fresh session can link... its
    # own Apple ID again (idempotent) — and a wrong Apple credential is 403.
    sub = unique_sub()
    mock_apple(respx.mock, sub=sub)
    tokens = client.post("/api/v1/auth/apple/callback", json=_callback_body(sub)).json()["data"]
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    bad = dict(body, raw_nonce=new_nonce())
    response = client.post("/api/v1/auth/apple/link", json=bad, headers=headers)
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "INVALID_APPLE_CREDENTIAL"


@respx.mock
def test_unlink_only_credential_is_refused(client, apple_enabled):
    sub = unique_sub()
    routes = mock_apple(respx.mock, sub=sub)
    tokens = client.post("/api/v1/auth/apple/callback", json=_callback_body(sub)).json()["data"]

    response = client.post("/api/v1/auth/apple/unlink", headers={"Authorization": f"Bearer {tokens['access_token']}"})

    assert response.status_code == 422
    assert routes["revoke"].call_count == 0


@respx.mock
def test_callback_shares_the_login_ip_rate_limit(client, apple_enabled):
    mock_apple(respx.mock, sub=unique_sub())
    statuses = []
    for _ in range(11):
        body = _callback_body(unique_sub())
        body["raw_nonce"] = new_nonce()  # invalid credential: cheap, creates nothing
        statuses.append(client.post("/api/v1/auth/apple/callback", json=body).status_code)

    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429
