"""M-A Phase 2: auth-service tells other services exactly which sign-in
sessions ended (`SESSION_REVOCATION_EVENTS_ENABLED`).

Through the real app and real Postgres/Redis; only the SMS/email boundary,
the broker (`EventPublisher.publish`) and, for the purge, avatar storage are
faked. With the switch on, the events are read from `auth.session_event_outbox`,
where each revocation records them in its own transaction (publishing them is
tests/test_session_event_outbox.py). Covers every revocation path, the switch being off (payloads exactly
as before), best-effort publishing, and that every new payload still parses
with the `AuthSecurityEvent` that consumers running the previous shared-lib
have.
"""

import asyncio
import uuid
from typing import Literal

import pytest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.core.external_clients import avatar_purge_storage
from sendlo_shared.event_bus import EVENT_REGISTRY, AuthSecurityEvent, AuthSessionRevokedEvent, EventPublisher
from sendlo_shared.security import decode_token
from tests.test_account_deletion_api import _admin_headers, _reverify, enabled  # noqa: F401 - fixture
from tests.test_auth_api import _register_full_via_api, _unique_email, _unique_phone
from tests.test_otp_only_auth import (  # noqa: F401 - fixtures
    _bearer,
    _legacy_user,
    _recover,
    _sql,
    _wait_for,
    captured,
    client,
    redis_sync,
)
from tests.test_unified_auth import _continue_with_phone, _fake_google, _google, _me, _tokens

settings = get_settings()
A = "/api/v1/auth"
INTERNAL = "/api/v1/internal/users"


def _query(statement: str, **params) -> list[tuple]:
    async def run():
        engine = create_async_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement), params)
                return [tuple(r) for r in result] if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _outboxed() -> list:
    """Events recorded in the outbox, oldest first, rebuilt the way the publisher rebuilds them."""
    return [
        EVENT_REGISTRY[name].model_validate(payload)
        for name, payload in _query("SELECT event_name, payload FROM auth.session_event_outbox ORDER BY seq")
    ]


def _clear(events: list) -> None:
    events.clear()
    _query("DELETE FROM auth.session_event_outbox")


@pytest.fixture
def events(monkeypatch):
    """Events published directly by the request, plus (through `_revoked`/`_security`) those recorded in the
    outbox. The outbox starts empty."""
    _query("DELETE FROM auth.session_event_outbox")
    published = []

    async def fake_publish(self, event, *args, **kwargs):
        published.append(event)

    monkeypatch.setattr(EventPublisher, "publish", fake_publish)
    return published


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setattr(settings, "session_revocation_events_enabled", True)


def _sid(tokens: dict) -> str:
    return decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    ).sid


def _uid(tokens: dict) -> str:
    return decode_token(
        tokens["access_token"], secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    ).sub


def _revoked(events) -> list[AuthSessionRevokedEvent]:
    return [e for e in [*events, *_outboxed()] if isinstance(e, AuthSessionRevokedEvent)]


def _security(events, action: str) -> list[AuthSecurityEvent]:
    return [e for e in [*events, *_outboxed()] if isinstance(e, AuthSecurityEvent) and e.action == action]


def _session(client, captured, redis_sync, phone: str) -> dict:
    return _tokens(_continue_with_phone(client, captured, redis_sync, phone))


def _change_phone(client, captured, tokens, new_phone: str) -> None:
    assert client.post(f"{A}/phone/change/start", json={"new_phone": new_phone}, headers=_bearer(tokens)).status_code == 200
    code = _wait_for(captured["phone"], new_phone)
    response = client.post(f"{A}/phone/change/verify", json={"code": code}, headers=_bearer(tokens))
    assert response.status_code == 200, response.text


# ------------------------------------------------------------------
# What consumers on the previous shared-lib (dc3aa97) parse
# ------------------------------------------------------------------
class _PreviousAuthSecurityEvent(BaseModel):
    """`AuthSecurityEvent` exactly as it was at dc3aa97 (pydantic's default: unknown fields ignored)."""

    event_id: str
    event_name: Literal["auth.security_event"]
    event_version: int = 1
    correlation_id: str | None = None
    occurred_at: str
    user_id: str
    action: Literal[
        "PASSWORD_CHANGED", "EMAIL_CHANGED", "PHONE_CHANGED", "GOOGLE_LINKED",
        "GOOGLE_UNLINKED", "SESSIONS_REVOKED", "LOGIN_FAILED",
    ]
    ip_address: str | None = None


def _parses_for_previous_consumers(event: AuthSecurityEvent) -> None:
    wire = event.model_dump(mode="json")
    old = _PreviousAuthSecurityEvent.model_validate(wire)
    assert old.action == event.action and old.user_id == event.user_id


# ------------------------------------------------------------------
# Switch off: nothing new is published
# ------------------------------------------------------------------
def test_switch_is_off_by_default():
    assert type(settings).model_fields["session_revocation_events_enabled"].default is False


def test_switch_off_publishes_exactly_what_it_did_before(client, captured, redis_sync, events):
    phone = _unique_phone()
    kept = _session(client, captured, redis_sync, phone)
    other = _session(client, captured, redis_sync, phone)
    assert client.post(f"{A}/logout", headers=_bearer(other)).status_code == 200
    _change_phone(client, captured, kept, _unique_phone())
    assert client.post(f"{A}/sessions/revoke-all", headers=_bearer(kept)).status_code == 200

    assert _revoked(events) == [] and _outboxed() == []
    for event in [e for e in events if isinstance(e, AuthSecurityEvent)]:
        assert event.kept_session_id is None and event.sessions_revoked is None
        wire = event.model_dump(mode="json", exclude_none=True)
        assert "kept_session_id" not in wire and "sessions_revoked" not in wire
        _parses_for_previous_consumers(event)
    assert _security(events, "PHONE_CHANGED") and _security(events, "SESSIONS_REVOKED")


# ------------------------------------------------------------------
# Single sessions: logout and refresh-token reuse
# ------------------------------------------------------------------
def test_logout_names_the_one_session_it_ended(client, captured, redis_sync, events, switch_on):
    phone = _unique_phone()
    tokens = _session(client, captured, redis_sync, phone)
    other = _session(client, captured, redis_sync, phone)

    assert client.post(f"{A}/logout", headers=_bearer(tokens)).status_code == 200

    [event] = _revoked(events)
    assert event.session_id == _sid(tokens) and event.all_sessions is False
    assert event.user_id == _uid(tokens) and event.reason == "LOGOUT"
    assert _sid(other) != event.session_id
    assert client.post(f"{A}/refresh", json={"refresh_token": other["refresh_token"]}).status_code == 200


def test_logging_out_an_ended_session_again_publishes_nothing(client, captured, redis_sync, events, switch_on):
    tokens = _session(client, captured, redis_sync, _unique_phone())
    _sql("UPDATE auth.sessions SET revoked_at = now() WHERE id = :sid", sid=uuid.UUID(_sid(tokens)))

    client.post(f"{A}/logout", headers=_bearer(tokens))

    assert _revoked(events) == []


def test_refresh_token_reuse_names_the_session_it_ended(client, captured, redis_sync, events, switch_on):
    tokens = _session(client, captured, redis_sync, _unique_phone())
    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 200

    reused = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]})

    assert reused.status_code == 401
    [event] = _revoked(events)
    assert event.reason == "REFRESH_REUSE" and event.session_id == _sid(tokens) and event.all_sessions is False
    assert _sql("SELECT revoked_at IS NOT NULL FROM auth.sessions WHERE id = :sid", sid=uuid.UUID(_sid(tokens)))
    # The session is already ended: presenting the token again ends nothing more.
    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert len(_revoked(events)) == 1


def test_a_broker_failure_never_fails_or_undoes_a_logout(client, captured, redis_sync, monkeypatch, switch_on):
    async def broken(self, event, *args, **kwargs):
        if isinstance(event, AuthSessionRevokedEvent):
            raise ConnectionError("broker down")

    monkeypatch.setattr(EventPublisher, "publish", broken)
    tokens = _session(client, captured, redis_sync, _unique_phone())

    assert client.post(f"{A}/logout", headers=_bearer(tokens)).status_code == 200
    assert _sql("SELECT revoked_at IS NOT NULL FROM auth.sessions WHERE id = :sid", sid=uuid.UUID(_sid(tokens)))
    # The request no longer publishes it: it is kept in the outbox for the publisher.
    [kept] = [e for e in _outboxed() if isinstance(e, AuthSessionRevokedEvent) and e.session_id == _sid(tokens)]
    assert kept.reason == "LOGOUT"


# ------------------------------------------------------------------
# Security events: revoke-all, phone change, first number, recovery
# ------------------------------------------------------------------
def test_sign_out_everywhere_keeps_no_session(client, captured, redis_sync, events, switch_on):
    phone = _unique_phone()
    _session(client, captured, redis_sync, phone)
    tokens = _session(client, captured, redis_sync, phone)

    assert client.post(f"{A}/sessions/revoke-all", headers=_bearer(tokens)).status_code == 200

    [event] = _security(events, "SESSIONS_REVOKED")
    assert event.sessions_revoked is True and event.kept_session_id is None
    assert _revoked(events) == []  # one event per revocation, no duplicate
    _parses_for_previous_consumers(event)
    assert _sql(
        "SELECT count(*) FROM auth.sessions WHERE user_id = :u AND revoked_at IS NULL", u=uuid.UUID(_uid(tokens))
    ) == 0


def test_replacing_a_number_keeps_the_session_that_made_the_change(client, captured, redis_sync, events, switch_on):
    phone = _unique_phone()
    other = _session(client, captured, redis_sync, phone)
    tokens = _session(client, captured, redis_sync, phone)

    _change_phone(client, captured, tokens, _unique_phone())

    [event] = _security(events, "PHONE_CHANGED")
    assert event.kept_session_id == _sid(tokens) and event.sessions_revoked is True
    _parses_for_previous_consumers(event)
    assert client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 200
    assert client.post(f"{A}/refresh", json={"refresh_token": other["refresh_token"]}).status_code == 401


def test_adding_a_first_number_signs_no_one_out(client, captured, monkeypatch, events, switch_on):
    _fake_google(monkeypatch, sub=f"g-{uuid.uuid4().hex}", email=_unique_email())
    other = _tokens(_google(client))
    tokens = _tokens(_google(client))
    assert _me(client, tokens)["phone"] is None

    _change_phone(client, captured, tokens, _unique_phone())

    [event] = _security(events, "PHONE_CHANGED")
    assert event.sessions_revoked is False and event.kept_session_id == _sid(tokens)
    _parses_for_previous_consumers(event)
    assert client.post(f"{A}/refresh", json={"refresh_token": other["refresh_token"]}).status_code == 200
    assert _revoked(events) == []


def test_recovery_ends_every_earlier_session(client, captured, redis_sync, events, switch_on):
    email, phone = _legacy_user(), _unique_phone()

    recovered = _tokens(_recover(client, captured, email, phone))

    changed, revoked = _security(events, "PHONE_CHANGED"), _security(events, "SESSIONS_REVOKED")
    assert len(changed) == len(revoked) == 1
    for event in changed + revoked:
        assert event.sessions_revoked is True and event.kept_session_id is None
        _parses_for_previous_consumers(event)
    # The recovering device's session is created after the revocation and is not named anywhere.
    assert _sid(recovered) not in {e.kept_session_id for e in changed + revoked}
    assert client.get(f"{A}/me", headers=_bearer(recovered)).status_code == 200


def test_taking_a_number_from_an_unfinished_sign_up_ends_its_sessions(client, captured, redis_sync, events, switch_on):
    email, phone = _legacy_user(), _unique_phone()
    unfinished = _session(client, captured, redis_sync, phone)

    _tokens(_recover(client, captured, email, phone))

    [event] = [e for e in _revoked(events) if e.user_id == _uid(unfinished)]
    assert event.all_sessions is True and event.session_id is None and event.reason == "SIGN_UP_RELEASED"


# ------------------------------------------------------------------
# Admin and deletion paths: every session of the account
# ------------------------------------------------------------------
def _account(client, captured) -> tuple[dict, str, str]:
    tokens, email, phone = _register_full_via_api(client, captured)
    return tokens, _uid(tokens), phone


def _all_sessions_event(events, user_id: str) -> AuthSessionRevokedEvent:
    [event] = [e for e in _revoked(events) if e.user_id == user_id]
    assert event.all_sessions is True and event.session_id is None
    return event


def test_suspension_ends_every_session(client, captured, events, switch_on):
    tokens, user_id, _ = _account(client, captured)
    response = client.patch(
        f"{INTERNAL}/{user_id}/status", json={"is_active": False, "reason": "test"}, headers=_admin_headers()
    )
    assert response.status_code == 200, response.text
    assert _all_sessions_event(events, user_id).reason == "ACCOUNT_SUSPENDED"

    # Re-activating revives nothing and publishes nothing.
    _clear(events)
    assert client.patch(
        f"{INTERNAL}/{user_id}/status", json={"is_active": True, "reason": "test"}, headers=_admin_headers()
    ).status_code == 200
    assert _revoked(events) == []


def test_admin_deletion_ends_every_session(client, captured, events, switch_on):
    _, user_id, _ = _account(client, captured)
    response = client.request("DELETE", f"{INTERNAL}/{user_id}", json={"reason": "test"}, headers=_admin_headers())
    assert response.status_code == 200, response.text
    assert _all_sessions_event(events, user_id).reason == "ACCOUNT_DELETED"


def test_deletion_lock_and_purge_end_every_session(client, captured, events, monkeypatch, switch_on):
    async def no_objects(*args, **kwargs):
        return None

    monkeypatch.setattr(avatar_purge_storage, "delete_prefix_strict", no_objects)
    _, user_id, _ = _account(client, captured)

    assert client.post(f"{INTERNAL}/{user_id}/deletion-lock", headers=_admin_headers()).status_code == 200
    assert _all_sessions_event(events, user_id).reason == "DELETION_LOCKED"

    _clear(events)
    purge = client.delete(f"{INTERNAL}/{user_id}/purge", headers=_admin_headers())
    assert purge.status_code == 200, purge.text
    assert _all_sessions_event(events, user_id).reason == "HARD_DELETED"


def test_a_deletion_request_ends_every_session(client, captured, events, enabled, switch_on):  # noqa: F811
    tokens, user_id, phone = _account(client, captured)
    code = _reverify(client, captured, tokens, phone)

    response = client.post(f"{A}/me/deletion-request", json={"otp_code": code}, headers=_bearer(tokens))

    assert response.status_code == 202, response.text
    assert _all_sessions_event(events, user_id).reason == "DELETION_REQUESTED"


@pytest.mark.parametrize(
    "path",
    ["status", "delete", "lock"],
)
def test_admin_paths_publish_nothing_while_the_switch_is_off(client, captured, events, path):
    _, user_id, _ = _account(client, captured)
    if path == "status":
        client.patch(f"{INTERNAL}/{user_id}/status", json={"is_active": False, "reason": "t"}, headers=_admin_headers())
    elif path == "delete":
        client.request("DELETE", f"{INTERNAL}/{user_id}", json={"reason": "t"}, headers=_admin_headers())
    else:
        client.post(f"{INTERNAL}/{user_id}/deletion-lock", headers=_admin_headers())
    assert _revoked(events) == []


# ------------------------------------------------------------------
# The event itself
# ------------------------------------------------------------------
def test_the_session_revoked_event_names_exactly_one_scope():
    one = AuthSessionRevokedEvent(user_id="u", session_id=str(uuid.uuid4()), reason="LOGOUT")
    every = AuthSessionRevokedEvent(user_id="u", all_sessions=True, reason="ACCOUNT_SUSPENDED")
    assert one.event_name == every.event_name == "auth.session_revoked"
    for bad in ({}, {"session_id": str(uuid.uuid4()), "all_sessions": True}):
        with pytest.raises(ValueError):
            AuthSessionRevokedEvent(user_id="u", reason="LOGOUT", **bad)
    # A reason this version doesn't know still parses (no fixed enum to outgrow).
    assert AuthSessionRevokedEvent(user_id="u", all_sessions=True, reason="SOMETHING_NEW").reason == "SOMETHING_NEW"
