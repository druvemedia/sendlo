"""M-A Phase 2: the session-revocation event contract.

- `auth.session_revoked` (`AuthSessionRevokedEvent`) round-trips through
  `EVENT_REGISTRY` and names exactly one scope;
- `AuthSecurityEvent`'s new `kept_session_id`/`sessions_revoked` are
  optional: old payloads still parse, new payloads parse for consumers that
  run the previous shared-lib (their `AuthSecurityEvent` has no such fields);
- a consumer whose shared-lib doesn't know `auth.session_revoked` skips it
  (acked, nothing raised, so nothing is dead-lettered).

Dispatch goes through the real `EventConsumer` with a stand-in client, so no
broker is needed.
"""

import uuid
from typing import Literal

import pytest
from pydantic import ValidationError

import sendlo_shared.event_bus.consumer as consumer_module
from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    AuthSecurityEvent,
    AuthSessionRevokedEvent,
    BaseEvent,
    EventConsumer,
)


class _PreviousAuthSecurityEvent(BaseEvent):
    """`AuthSecurityEvent` exactly as it was before Phase 2 (dc3aa97)."""

    event_name: Literal["auth.security_event"] = "auth.security_event"
    user_id: str
    action: Literal[
        "PASSWORD_CHANGED", "EMAIL_CHANGED", "PHONE_CHANGED", "GOOGLE_LINKED",
        "GOOGLE_UNLINKED", "SESSIONS_REVOKED", "LOGIN_FAILED",
    ]
    ip_address: str | None = None


class _CapturingClient:
    """Stands in for `RabbitMQClient`: keeps the dispatch function `EventConsumer` registers."""

    can_reject_interrupted = True

    def __init__(self) -> None:
        self.dispatch = None

    async def consume(self, *, handler, **kwargs) -> None:
        self.dispatch = handler


async def _dispatcher(handled: list):
    client = _CapturingClient()

    async def handler(event) -> None:
        handled.append(event)

    await EventConsumer(client).consume(queue_name="q", routing_keys=["auth.#"], handler=handler)
    return client.dispatch


def _wire(event: BaseEvent) -> dict:
    return event.model_dump(mode="json")


# --- auth.session_revoked ----------------------------------------------------------------------------------------


def test_session_revoked_is_registered_under_its_own_name():
    assert EVENT_REGISTRY["auth.session_revoked"] is AuthSessionRevokedEvent
    assert EVENT_REGISTRY["auth.security_event"] is AuthSecurityEvent


@pytest.mark.parametrize(
    "scope",
    [{"session_id": str(uuid.uuid4())}, {"all_sessions": True}],
    ids=["one-session", "every-session"],
)
def test_session_revoked_round_trips(scope):
    event = AuthSessionRevokedEvent(user_id=str(uuid.uuid4()), reason="LOGOUT", **scope)
    again = EVENT_REGISTRY[event.event_name].model_validate(_wire(event))
    assert again == event


@pytest.mark.parametrize(
    "scope",
    [{}, {"all_sessions": False}, {"session_id": str(uuid.uuid4()), "all_sessions": True}],
    ids=["none", "explicitly-none", "both"],
)
def test_session_revoked_needs_exactly_one_scope(scope):
    with pytest.raises(ValidationError):
        AuthSessionRevokedEvent(user_id="u", reason="LOGOUT", **scope)


def test_session_revoked_reason_is_open_ended():
    """New reasons can be added without older consumers rejecting the event."""
    payload = _wire(AuthSessionRevokedEvent(user_id="u", all_sessions=True, reason="ACCOUNT_SUSPENDED"))
    payload["reason"] = "A_REASON_ADDED_LATER"
    assert AuthSessionRevokedEvent.model_validate(payload).reason == "A_REASON_ADDED_LATER"


# --- auth.security_event: additive fields --------------------------------------------------------------------------


def test_security_event_new_fields_are_optional_and_unset_by_default():
    event = AuthSecurityEvent(user_id="u", action="SESSIONS_REVOKED")
    assert event.kept_session_id is None and event.sessions_revoked is None


def test_a_payload_from_before_phase_2_still_parses():
    old = _wire(_PreviousAuthSecurityEvent(user_id="u", action="PHONE_CHANGED"))
    event = AuthSecurityEvent.model_validate(old)
    assert event.action == "PHONE_CHANGED" and event.kept_session_id is None and event.sessions_revoked is None


@pytest.mark.parametrize(
    ("action", "kept", "revoked"),
    [("PHONE_CHANGED", str(uuid.uuid4()), True), ("PHONE_CHANGED", str(uuid.uuid4()), False),
     ("SESSIONS_REVOKED", None, True)],
)
def test_a_phase_2_payload_parses_with_the_previous_schema(action, kept, revoked):
    new = AuthSecurityEvent(user_id="u", action=action, kept_session_id=kept, sessions_revoked=revoked)
    old = _PreviousAuthSecurityEvent.model_validate(_wire(new))
    assert (old.event_id, old.action, old.user_id) == (new.event_id, action, "u")
    assert AuthSecurityEvent.model_validate(_wire(new)) == new


# --- what a consumer does with them --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_consumer_on_the_previous_shared_lib_skips_session_revoked(monkeypatch):
    previous_registry = {k: v for k, v in EVENT_REGISTRY.items() if k != "auth.session_revoked"}
    previous_registry["auth.security_event"] = _PreviousAuthSecurityEvent
    monkeypatch.setattr(consumer_module, "EVENT_REGISTRY", previous_registry)
    handled: list = []
    dispatch = await _dispatcher(handled)

    # Unknown event: returns normally, so the message is acked, never dead-lettered.
    await dispatch(_wire(AuthSessionRevokedEvent(user_id="u", all_sessions=True, reason="LOGOUT")), None)
    assert handled == []

    # The extended security event is handled, the new fields ignored.
    new = AuthSecurityEvent(user_id="u", action="PHONE_CHANGED", kept_session_id=str(uuid.uuid4()), sessions_revoked=True)
    await dispatch(_wire(new), None)
    assert [type(e) for e in handled] == [_PreviousAuthSecurityEvent] and handled[0].action == "PHONE_CHANGED"


@pytest.mark.asyncio
async def test_a_current_consumer_gets_both_events_in_full():
    handled: list = []
    dispatch = await _dispatcher(handled)
    kept = str(uuid.uuid4())
    await dispatch(_wire(AuthSecurityEvent(user_id="u", action="PHONE_CHANGED", kept_session_id=kept, sessions_revoked=False)), None)
    await dispatch(_wire(AuthSessionRevokedEvent(user_id="u", session_id=kept, reason="LOGOUT")), None)
    assert handled[0].kept_session_id == kept and handled[0].sessions_revoked is False
    assert isinstance(handled[1], AuthSessionRevokedEvent) and handled[1].session_id == kept
