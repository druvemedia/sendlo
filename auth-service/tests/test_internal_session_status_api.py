"""`POST /api/v1/internal/sessions/status`, through the real app and real
Postgres/Redis (only the SMS/email boundary is faked).

The endpoint answers one question for a peer service — "is this access
token's session still live?" — so every way a session ends must flip the
answer to `false`, and the session that survives a phone change must stay
`true`. notification-service relies on it to refuse push-token registration
for an ended session.
"""

import uuid

import pytest

from app.core.config import get_settings
from sendlo_shared.security import decode_token
from tests.test_auth_api import _login_via_api, _register_full_via_api, _unique_phone
from tests.test_otp_only_auth import (  # noqa: F401 - fixtures
    A,
    _bearer,
    _recover,
    _sql,
    _wait_for,
    captured,
    client,
    redis_sync,
)

settings = get_settings()
STATUS = "/api/v1/internal/sessions/status"
SERVICE = {"Authorization": f"Bearer {settings.admin_service_credential}"}


def _claims(tokens: dict):
    return decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )


def _active(client, tokens: dict, *, user_id: str | None = None) -> bool:
    claims = _claims(tokens)
    response = client.post(
        STATUS, json={"session_id": claims.sid, "user_id": user_id or claims.sub}, headers=SERVICE
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == {"active"}  # a bare boolean: no session or user details
    return data["active"]


# ------------------------------------------------------------------
# Caller authentication and request shape
# ------------------------------------------------------------------
def test_status_requires_the_service_credential(client):
    body = {"session_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4())}
    assert client.post(STATUS, json=body).status_code == 401
    wrong = {"Authorization": "Bearer not-the-real-credential"}
    assert client.post(STATUS, json=body, headers=wrong).status_code == 401


def test_a_user_access_token_is_not_a_service_credential(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    claims = _claims(tokens)
    body = {"session_id": claims.sid, "user_id": claims.sub}
    assert client.post(STATUS, json=body, headers=_bearer(tokens)).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "not-a-uuid", "user_id": str(uuid.uuid4())},
        {"session_id": str(uuid.uuid4())},
        {"user_id": str(uuid.uuid4())},
        {"session_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()), "extra": "x"},
    ],
)
def test_malformed_requests_are_rejected(client, body):
    assert client.post(STATUS, json=body, headers=SERVICE).status_code == 422


def test_an_unknown_session_is_not_active(client):
    body = {"session_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4())}
    response = client.post(STATUS, json=body, headers=SERVICE)
    assert response.status_code == 200
    assert response.json()["data"] == {"active": False}


# ------------------------------------------------------------------
# Live sessions
# ------------------------------------------------------------------
def test_a_new_session_is_active_and_stays_active_across_refresh(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    assert _active(client, tokens) is True

    refreshed = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 200
    refreshed = refreshed.json()["data"]
    assert _claims(refreshed).sid == _claims(tokens).sid
    assert _active(client, refreshed) is True


def test_a_session_is_never_active_for_a_different_user(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    other, _, _ = _register_full_via_api(client, captured)
    assert _active(client, tokens, user_id=_claims(other).sub) is False
    assert _active(client, tokens, user_id=str(uuid.uuid4())) is False
    assert _active(client, tokens) is True


# ------------------------------------------------------------------
# Every way a session ends
# ------------------------------------------------------------------
def test_logout_ends_only_that_session(client, captured):
    first, _, phone = _register_full_via_api(client, captured)
    second = _login_via_api(client, captured, phone).json()["data"]

    assert client.post(f"{A}/logout", headers=_bearer(first)).status_code == 200

    assert _active(client, first) is False
    assert _active(client, second) is True


def test_sign_out_everywhere_ends_every_session(client, captured):
    first, _, phone = _register_full_via_api(client, captured)
    second = _login_via_api(client, captured, phone).json()["data"]

    assert client.post(f"{A}/sessions/revoke-all", headers=_bearer(first)).status_code == 200

    assert _active(client, first) is False
    assert _active(client, second) is False


def test_replacing_the_phone_number_keeps_only_the_session_that_made_the_change(client, captured):
    current, _, phone = _register_full_via_api(client, captured)
    other = _login_via_api(client, captured, phone).json()["data"]
    new_phone = _unique_phone()

    start = client.post(f"{A}/phone/change/start", json={"new_phone": new_phone}, headers=_bearer(current))
    assert start.status_code == 200, start.text
    code = _wait_for(captured["phone"], new_phone)
    verify = client.post(f"{A}/phone/change/verify", json={"code": code}, headers=_bearer(current))
    assert verify.status_code == 200, verify.text

    assert _active(client, current) is True
    assert _active(client, other) is False


def test_phone_recovery_ends_every_earlier_session(client, captured):
    old, email, _ = _register_full_via_api(client, captured)
    captured["email"].clear(), captured["phone"].clear()

    recovered = _recover(client, captured, email, _unique_phone())
    assert recovered.status_code == 200

    assert _active(client, old) is False
    assert _active(client, recovered.json()["data"]) is True


def test_refresh_token_reuse_ends_the_session(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    rotated = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).json()["data"]
    assert _active(client, rotated) is True

    replay = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert replay.status_code == 401

    assert _active(client, rotated) is False
    assert _active(client, tokens) is False


def test_an_expired_session_is_not_active(client, captured):
    tokens, _, _ = _register_full_via_api(client, captured)
    _sql(
        "UPDATE auth.sessions SET expires_at = now() - interval '1 second' WHERE id = :sid",
        sid=uuid.UUID(_claims(tokens).sid),
    )
    assert _active(client, tokens) is False


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE auth.users SET is_active = false WHERE id = :uid",
        "UPDATE auth.users SET deletion_requested_at = now() WHERE id = :uid",
        "UPDATE auth.users SET deleted_at = now() WHERE id = :uid",
    ],
    ids=["suspended", "deletion-requested", "deleted"],
)
def test_a_session_of_an_account_that_may_not_sign_in_is_not_active(client, captured, change):
    tokens, _, _ = _register_full_via_api(client, captured)
    assert _active(client, tokens) is True
    _sql(change, uid=uuid.UUID(_claims(tokens).sub))
    assert _active(client, tokens) is False


def test_the_check_only_reads(client, captured):
    """Asking must not touch the session (no last-seen bump, no rotation)."""
    tokens, _, _ = _register_full_via_api(client, captured)
    sid = uuid.UUID(_claims(tokens).sid)
    query = "SELECT md5(row(s.*)::text) FROM auth.sessions s WHERE id = :sid"
    before = _sql(query, sid=sid)
    for _ in range(3):
        assert _active(client, tokens) is True
    assert _sql(query, sid=sid) == before
