"""M-A Phase 2: each push registration is bound to the sign-in session that
made it, and only the registrations of the sessions that ended are switched
off.

- migration `e7b2c4d9a1f6`: nullable `device_tokens.session_id` + index;
- `POST /notifications/device-tokens` binds the row to the token's `sid`
  (with the session check on or off), moves it to a new session, binds a
  legacy row (NULL) the first time it registers again, and never returns it;
- the consumer: `auth.security_event` with `kept_session_id` /
  `sessions_revoked`, events from before Phase 2, `auth.session_revoked` for
  one session or all of them, legacy NULL rows, malformed ids;
- ordering and redelivery, and races with real concurrent transactions
  under the Phase 1 per-user lock;
- DLQ replay of `auth.session_revoked` needs the same confirmation as a
  session-ending security event.

Phase 1 (the session check itself, fail-closed) is
tests/test_push_session_validation.py; auth-service's side is
auth-service/tests/test_session_revocation_events.py.
"""

import asyncio
import contextlib
import itertools
import uuid
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, func, select

import app.api.deps as deps
from app.clients.auth_service_client import SessionStatusUnavailable
from app.core.config import get_settings
from app.db.session import database
from app.models.device_token import DeviceToken
from app.models.enums import Platform
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.repositories.device_token_repository import DeviceTokenRepository
from app.services.device_token_service import DeviceTokenService
from app.services.session_validation import SessionInactiveException
from app.workers import notification_event_consumer
from app.workers.notification_event_consumer import ROUTING_KEYS
from sendlo_shared.event_bus import AuthSecurityEvent, AuthSessionRevokedEvent
from tests.test_push_session_validation import (  # noqa: F401 - fixtures
    STILL_WAITING,
    URL,
    _android,
    _cleanup,
    _fcm,
    _headers,
    _paused_until,
    _sql,
    client,
    sessions,
)
from tests.test_unified_notifications_phase2_dlq_replay import DLQ, SOURCE, FakeBroker, FakeLedger, body, death, do_replay

settings = get_settings()
SERVICE_ROOT = Path(__file__).resolve().parents[1]


def _bound(user_id: uuid.UUID) -> dict[str, tuple[bool, str | None]]:
    """device_id -> (is_valid, session_id) as committed."""
    return {
        device: (valid, str(sid) if sid else None)
        for device, valid, sid in _sql(
            "SELECT device_id, is_valid, session_id FROM notification.device_tokens WHERE user_id = :u", u=user_id
        )
    }


# --- migration -------------------------------------------------------------------------------------------------


def test_the_migration_follows_phase_1():
    config = Config(str(SERVICE_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(SERVICE_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision("e7b2c4d9a1f6").down_revision == "d3e8b1f5a7c4"
    # Followed by the processed-events table (tests/test_session_event_idempotency.py) and the workflow failure
    # tier (tests/test_workflow_failed_in_app_mandatory.py).
    assert scripts.get_heads() == ["b8d3f7a1c5e2"]
    assert scripts.get_revision("b8d3f7a1c5e2").down_revision == "a4f1c8e2d9b7"
    assert scripts.get_revision("a4f1c8e2d9b7").down_revision == "e7b2c4d9a1f6"


def test_the_column_is_a_nullable_uuid_with_an_index():
    [(data_type, nullable)] = _sql(
        "SELECT data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'notification' AND table_name = 'device_tokens' AND column_name = 'session_id'"
    )
    assert (data_type, nullable) == ("uuid", "YES")
    [(definition,)] = _sql(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'notification' AND indexname = 'ix_device_tokens_user_session'"
    )
    assert "(user_id, session_id)" in definition


# --- registration binds the row --------------------------------------------------------------------------------


@pytest.mark.parametrize("check", ["off", "on"])
def test_registration_binds_the_row_to_the_session(client, sessions, monkeypatch, check):
    if check == "on":
        sessions(True)
    else:
        monkeypatch.setattr(deps.settings, "device_registration_session_check_enabled", False)
    user, sid = uuid.uuid4(), uuid.uuid4()
    try:
        assert client.post(URL, json=_android("d1", f"{user}-1"), headers=_headers(user, sid)).status_code == 200
        assert _bound(user) == {"d1": (True, str(sid))}
    finally:
        _cleanup(user)


def test_a_device_that_signed_in_again_moves_to_its_new_session(client):
    user, first, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        client.post(URL, json=_android("d1", f"{user}-a"), headers=_headers(user, first))
        assert client.post(URL, json=_android("d1", f"{user}-b"), headers=_headers(user, second)).status_code == 200
        assert _bound(user) == {"d1": (True, str(second))}
    finally:
        _cleanup(user)


def test_a_token_without_a_session_id_registers_unbound(client):
    """Only possible while the session check is off (with it on, such a token is refused: Phase 1)."""
    user = uuid.uuid4()
    try:
        assert client.post(URL, json=_android("d1", f"{user}-nosid"), headers=_headers(user, None)).status_code == 200
        assert _bound(user) == {"d1": (True, None)}
    finally:
        _cleanup(user)


async def _seed(user_id: uuid.UUID, device_id: str, session_id: uuid.UUID | None, *, valid: bool = True) -> None:
    async with database.session_scope() as session:
        session.add(DeviceToken(
            user_id=user_id, platform=Platform.ANDROID, device_id=device_id, is_valid=valid, session_id=session_id,
            credential={"registration_token": _fcm(f"{user_id}-{device_id}-seed")},
        ))


def _seed_committed(user_id: uuid.UUID, device_id: str, *, valid: bool = True) -> None:
    """A legacy row (no session), through a standalone engine (for tests that use the TestClient)."""
    _sql(
        "INSERT INTO notification.device_tokens (id, user_id, platform, device_id, credential, is_valid, created_at, "
        "updated_at) VALUES (:id, :u, 'ANDROID', :d, CAST(:c AS jsonb), :v, now(), now())",
        id=uuid.uuid4(), u=user_id, d=device_id, v=valid,
        c='{"registration_token": "%s"}' % _fcm(f"{user_id}-{device_id}-seed"),
    )


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
def test_a_legacy_row_is_bound_when_the_device_registers_again(client, valid):
    user, sid = uuid.uuid4(), uuid.uuid4()
    _seed_committed(user, "d1", valid=valid)
    try:
        assert _bound(user) == {"d1": (valid, None)}
        assert client.post(URL, json=_android("d1", f"{user}-again"), headers=_headers(user, sid)).status_code == 200
        assert _bound(user) == {"d1": (True, str(sid))}
    finally:
        _cleanup(user)


def test_the_api_never_returns_the_session(client):
    user, sid = uuid.uuid4(), uuid.uuid4()
    try:
        registered = client.post(URL, json=_android("d1", f"{user}-x"), headers=_headers(user, sid))
        listed = client.get(URL, headers=_headers(user, sid))
        for response in (registered, listed):
            assert response.status_code == 200
            assert "session_id" not in response.text and str(sid) not in response.text
    finally:
        _cleanup(user)


@pytest.mark.parametrize(
    ("answers", "status"),
    [((False,), 401), ((True, False), 401), ((SessionStatusUnavailable(),), 503), ((True, SessionStatusUnavailable()), 503)],
    ids=["ended-before-write", "ended-before-commit", "unavailable-before-write", "unavailable-before-commit"],
)
def test_a_refused_registration_leaves_a_legacy_row_unbound_and_unchanged(client, sessions, answers, status):
    """Phase 1's refusals (fail-closed included) are unchanged and roll the binding back with everything else."""
    user = uuid.uuid4()
    _seed_committed(user, "d1")
    before = _sql("SELECT credential::text FROM notification.device_tokens WHERE user_id = :u", u=user)
    sessions(*answers)
    try:
        response = client.post(URL, json=_android("d1", f"{user}-new"), headers=_headers(user, uuid.uuid4()))
        assert response.status_code == status
        assert _bound(user) == {"d1": (True, None)}
        assert _sql("SELECT credential::text FROM notification.device_tokens WHERE user_id = :u", u=user) == before
    finally:
        _cleanup(user)


def test_token_ownership_moves_and_a_revocation_of_the_old_owner_leaves_it_alone(client):
    first, second = uuid.uuid4(), uuid.uuid4()
    first_sid, second_sid = uuid.uuid4(), uuid.uuid4()
    shared = _android("shared-phone", f"{first}-shared")
    try:
        client.post(URL, json=shared, headers=_headers(first, first_sid))
        assert client.post(URL, json=shared, headers=_headers(second, second_sid)).status_code == 200
        assert _bound(first) == {"shared-phone": (False, str(first_sid))}
        assert _bound(second) == {"shared-phone": (True, str(second_sid))}

        for event in (
            AuthSessionRevokedEvent(user_id=str(first), session_id=str(first_sid), reason="LOGOUT"),
            AuthSessionRevokedEvent(user_id=str(first), all_sessions=True, reason="ACCOUNT_SUSPENDED"),
        ):
            client.portal.call(notification_event_consumer.handle_event, event)
        assert _bound(second) == {"shared-phone": (True, str(second_sid))}
    finally:
        _cleanup(first, second)


def test_the_device_cap_still_applies_across_sessions(client, monkeypatch):
    monkeypatch.setattr(deps.settings, "notification_max_devices_per_user", 2)
    user = uuid.uuid4()
    sids = [uuid.uuid4() for _ in range(3)]
    try:
        for n, sid in enumerate(sids):
            assert client.post(URL, json=_android(f"d{n}", f"{user}-{n}"), headers=_headers(user, sid)).status_code == 200
        assert _bound(user) == {"d1": (True, str(sids[1])), "d2": (True, str(sids[2]))}
        # Ending the session of the device that was removed over the cap touches nothing else.
        client.portal.call(
            notification_event_consumer.handle_event,
            AuthSessionRevokedEvent(user_id=str(user), session_id=str(sids[0]), reason="LOGOUT"),
        )
        assert _bound(user) == {"d1": (True, str(sids[1])), "d2": (True, str(sids[2]))}
    finally:
        _cleanup(user)


# --- the consumer ----------------------------------------------------------------------------------------------


class _Account:
    """A user with a device per session (k = kept / s1, o = other / s2) and one legacy row (no session)."""

    def __init__(self) -> None:
        self.user, self.kept, self.other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def seed(self) -> "_Account":
        await _seed(self.user, "kept", self.kept)
        await _seed(self.user, "other", self.other)
        await _seed(self.user, "legacy", None)
        return self

    async def validity(self) -> dict[str, bool]:
        async with database.session_scope() as session:
            rows = await session.execute(
                select(DeviceToken.device_id, DeviceToken.is_valid).where(DeviceToken.user_id == self.user)
            )
            return dict(rows.all())

    def security(self, action: str, **fields) -> AuthSecurityEvent:
        return AuthSecurityEvent(user_id=str(self.user), action=action, **fields)

    def ended(self, session_id: uuid.UUID | str | None = None, **fields) -> AuthSessionRevokedEvent:
        if session_id is not None:
            fields["session_id"] = str(session_id)
        return AuthSessionRevokedEvent(user_id=str(self.user), reason=fields.pop("reason", "LOGOUT"), **fields)

    async def delete(self) -> None:
        async with database.session_scope() as session:
            await session.execute(delete(DeviceToken).where(DeviceToken.user_id == self.user))


ALL_VALID = {"kept": True, "other": True, "legacy": True}
NONE_VALID = {"kept": False, "other": False, "legacy": False}
ONLY_KEPT = {"kept": True, "other": False, "legacy": False}


def _cases(account: _Account):
    a = account
    return {
        "phone-replaced-keeps-its-session": (
            a.security("PHONE_CHANGED", kept_session_id=str(a.kept), sessions_revoked=True), ONLY_KEPT),
        "first-number-signs-no-one-out": (
            a.security("PHONE_CHANGED", kept_session_id=str(a.kept), sessions_revoked=False), ALL_VALID),
        "sign-out-everywhere": (a.security("SESSIONS_REVOKED", sessions_revoked=True), NONE_VALID),
        "recovery": (a.security("PHONE_CHANGED", sessions_revoked=True), NONE_VALID),
        "old-format-phone-changed": (a.security("PHONE_CHANGED"), NONE_VALID),
        "old-format-sessions-revoked": (a.security("SESSIONS_REVOKED"), NONE_VALID),
        # SESSIONS_REVOKED always ended sessions: a contradictory "false" is not trusted.
        "sessions-revoked-false-is-not-trusted": (a.security("SESSIONS_REVOKED", sessions_revoked=False), NONE_VALID),
        "malformed-kept-session": (
            a.security("PHONE_CHANGED", kept_session_id="not-a-uuid", sessions_revoked=True), NONE_VALID),
        "logout": (a.ended(a.other), {"kept": True, "other": False, "legacy": False}),
        "refresh-reuse": (a.ended(a.kept, reason="REFRESH_REUSE"), {"kept": False, "other": True, "legacy": False}),
        "unknown-session": (a.ended(uuid.uuid4()), {"kept": True, "other": True, "legacy": False}),
        "malformed-session": (a.ended("not-a-uuid"), NONE_VALID),
        "every-session": (a.ended(all_sessions=True, reason="ACCOUNT_SUSPENDED"), NONE_VALID),
        "email-changed-ends-nothing": (a.security("EMAIL_CHANGED"), ALL_VALID),
        "failed-login-ends-nothing": (a.security("LOGIN_FAILED"), ALL_VALID),
    }


CASES = list(_cases(_Account()))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_the_consumer_switches_off_exactly_the_ended_sessions(case):
    account = await _Account().seed()
    bystander = await _Account().seed()
    event, expected = _cases(account)[case]
    try:
        await notification_event_consumer.handle_event(event)
        assert await account.validity() == expected
        assert await bystander.validity() == ALL_VALID
        async with database.session_scope() as session:
            for model, column in (
                (NotificationDelivery, NotificationDelivery.recipient_user_id),
                (InAppNotification, InAppNotification.user_id),
            ):
                count = await session.scalar(select(func.count()).select_from(model).where(column == account.user))
                assert count == 0, f"{case} must not notify anyone"
    finally:
        await account.delete()
        await bystander.delete()


@pytest.mark.asyncio
async def test_order_and_redelivery_do_not_change_the_outcome():
    """Invalidations only ever switch rows off, so any order of the same events (and any redelivery)
    ends in the same state."""
    template = _Account()
    events = lambda a: [  # noqa: E731
        a.ended(a.other),
        a.security("PHONE_CHANGED", kept_session_id=str(a.kept), sessions_revoked=False),
        a.ended(uuid.uuid4()),
    ]
    outcomes = set()
    for order in itertools.permutations(range(len(events(template)))):
        account = await _Account().seed()
        try:
            batch = events(account)
            for index in order:
                await notification_event_consumer.handle_event(batch[index])
                await notification_event_consumer.handle_event(batch[index])  # redelivered
            outcomes.add(tuple(sorted((await account.validity()).items())))
        finally:
            await account.delete()
    assert outcomes == {(("kept", True), ("legacy", False), ("other", False))}


@pytest.mark.asyncio
async def test_a_device_that_registers_again_after_its_old_session_ended_stays_on():
    """A late `auth.session_revoked` for the session the device used before does not switch off the
    registration it has since made from its new session."""
    account = await _Account().seed()
    new_session = uuid.uuid4()
    try:
        await _register(account.user, "other", new_session)
        await notification_event_consumer.handle_event(account.ended(account.other))
        validity = await account.validity()
        assert validity["other"] is True and validity["legacy"] is False
    finally:
        await account.delete()


# --- races, with real concurrent transactions ------------------------------------------------------------------


async def _register(user_id: uuid.UUID, device_id: str, session_id: uuid.UUID | None, *, before_commit=None) -> None:
    """One registration in its own transaction, as the route runs it: lock, write, `before_commit`, commit."""
    async with database.session_factory() as session:
        service = DeviceTokenService(device_token_repo=DeviceTokenRepository(session), settings=settings)
        try:
            await service.register(
                user_id=user_id, platform=Platform.ANDROID, device_id=device_id, session_id=session_id,
                credential={"registration_token": _fcm(f"{user_id}-{device_id}-{uuid.uuid4().hex[:6]}")},
                before_commit=before_commit,
            )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def _race(account: _Account, *, device: str, session_id: uuid.UUID, event) -> None:
    """Registration of `device` under `session_id` is written and paused before commit; `event` arrives and
    must wait for it, then apply to the committed row."""
    written, release = asyncio.Event(), asyncio.Event()
    registration = asyncio.create_task(
        _register(account.user, device, session_id, before_commit=_paused_until(written, release))
    )
    consumer = None
    try:
        await asyncio.wait_for(written.wait(), 10)
        consumer = asyncio.create_task(notification_event_consumer.handle_event(event))
        await asyncio.sleep(STILL_WAITING)
        assert not consumer.done(), "the consumer must wait for the registration's transaction"
        release.set()
        await asyncio.wait_for(registration, 10)
        await asyncio.wait_for(consumer, 10)
    finally:
        release.set()
        for task in (registration, consumer):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("device", ["other", "legacy", "new"])
async def test_ending_a_session_waits_for_its_registration_in_flight_and_switches_it_off(device):
    account = await _Account().seed()
    try:
        await _race(account, device=device, session_id=account.other, event=account.ended(account.other))
        validity = await account.validity()
        assert validity[device] is False
        assert validity["kept"] is True
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_legacy_row_bound_to_a_live_session_in_flight_survives_another_sessions_end():
    account = await _Account().seed()
    try:
        await _race(account, device="legacy", session_id=account.kept, event=account.ended(account.other))
        assert await account.validity() == {"kept": True, "other": False, "legacy": True}
        async with database.session_scope() as session:
            bound_to = await session.scalar(
                select(DeviceToken.session_id).where(DeviceToken.user_id == account.user, DeviceToken.device_id == "legacy")
            )
        assert bound_to == account.kept
    finally:
        await account.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize(("device", "session", "survives"), [("kept", "kept", True), ("other", "other", False)])
async def test_a_phone_change_and_a_registration_in_flight(device, session, survives):
    """The session that made the change keeps its device even if it registers during the change; any other
    session's registration in flight is switched off."""
    account = await _Account().seed()
    event = account.security("PHONE_CHANGED", kept_session_id=str(account.kept), sessions_revoked=True)
    try:
        await _race(account, device=device, session_id=getattr(account, session), event=event)
        assert (await account.validity())[device] is survives
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_registration_waits_for_a_session_ending_in_flight_and_is_then_refused():
    account = await _Account().seed()
    revoked = {"done": False}

    async def second_check() -> None:
        if revoked["done"]:
            raise SessionInactiveException()

    registration = None
    try:
        async with database.session_factory() as consumer_session:
            try:
                invalidated = await DeviceTokenRepository(consumer_session).invalidate_session(
                    account.user, session_id=account.other
                )
                assert invalidated == 2  # its own row and the legacy row
                registration = asyncio.create_task(
                    _register(account.user, "other", account.other, before_commit=second_check)
                )
                await asyncio.sleep(STILL_WAITING)
                assert not registration.done(), "the registration must wait for the consumer's transaction"
                revoked["done"] = True
                await consumer_session.commit()
            except BaseException:
                await consumer_session.rollback()  # release the rows and the lock before cleaning up
                raise

        with pytest.raises(SessionInactiveException):
            await asyncio.wait_for(registration, 10)
        assert await account.validity() == {"kept": True, "other": False, "legacy": False}
    finally:
        if registration is not None and not registration.done():
            registration.cancel()
            with contextlib.suppress(BaseException):
                await registration
        await asyncio.wait_for(account.delete(), 10)


# --- DLQ ---------------------------------------------------------------------------------------------------------


def test_session_revoked_is_bound_to_the_notification_queue():
    assert "auth.session_revoked" in ROUTING_KEYS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope", [{"session_id": str(uuid.uuid4())}, {"all_sessions": True}], ids=["one-session", "every-session"]
)
async def test_replaying_session_revoked_needs_explicit_confirmation(scope):
    broker = FakeBroker()
    event_id, raw = body("auth.session_revoked", user_id=str(uuid.uuid4()), reason="LOGOUT", **scope)
    broker.add(DLQ, raw, death())

    code, result = await do_replay(broker, FakeLedger(), event_id)
    assert result["result"] == "side_effect_confirmation_required"
    assert not broker.queues[SOURCE] and len(broker.queues[DLQ]) == 1

    code, result = await do_replay(broker, FakeLedger(), event_id, confirm_device_token_invalidation=True)
    assert result["result"] != "side_effect_confirmation_required"
    assert len(broker.queues[SOURCE]) == 1 and not broker.queues[DLQ]
