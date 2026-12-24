"""M-A Phase 2: the consumer applies each session-ending event exactly once, and
nothing else can undo it.

auth-service publishes these events at least once (its outbox republishes an
event whose "published" mark was lost; RabbitMQ redelivers a message whose ack
was lost; an operator may replay one from the DLQ). The consumer:

- applies the device-token invalidation in its own transaction, recording the
  `event_id` in `notification.processed_session_events` (migration
  `a4f1c8e2d9b7`) in the same transaction, and skips an id already recorded:
  a duplicate cannot switch off a device that signed in again in between;
- commits it before the rules engine runs: a rules-engine failure (and the
  message going to the DLQ) no longer leaves every device on;
- retries a transient database error a few times before giving up;
- survives a crash part-way (nothing recorded, so the redelivery applies it).

A late FIRST delivery is not a duplicate: an all-sessions event that arrives after the user signed in again
switches off the newer device once (documented availability trade-off); a single-session event never does.

Real Postgres, real consumer handler.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy import exc as sa_exc

from app.db.session import database
from app.models.processed_session_event import ProcessedSessionEvent
from app.services import rules_engine_service
from app.services.device_token_service import DeviceTokenService
from app.workers import notification_event_consumer as consumer
from sendlo_shared.event_bus import AuthSecurityEvent, AuthSessionRevokedEvent
from tests.test_push_session_binding import ALL_VALID, NONE_VALID, ONLY_KEPT, _Account, _register


async def _recorded(event_id: str) -> int:
    async with database.session_scope() as session:
        return await session.scalar(
            select(func.count()).select_from(ProcessedSessionEvent).where(ProcessedSessionEvent.event_id == event_id)
        )


def _every_session(account: _Account) -> list:
    return [
        account.security("SESSIONS_REVOKED", sessions_revoked=True),
        account.security("PHONE_CHANGED", sessions_revoked=True),
        account.security("SESSIONS_REVOKED"),  # from before Phase 2
        account.ended(all_sessions=True, reason="ACCOUNT_SUSPENDED"),
    ]


@pytest.fixture
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(consumer, "SESSION_END_RETRY_SECONDS", (0.01, 0.01, 0.01))


# --- duplicates -------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(4), ids=["revoke-all", "recovery", "old-format", "suspension"])
async def test_a_duplicate_does_not_switch_off_a_device_that_signed_in_again(index):
    account = await _Account().seed()
    event = _every_session(account)[index]
    try:
        await consumer.handle_event(event)
        assert await account.validity() == NONE_VALID

        # The user signs in again on the "kept" phone, which registers from its new session.
        await _register(account.user, "kept", uuid.uuid4())
        # The same event again (outbox republish, broker redelivery, DLQ replay): already applied, skipped.
        await consumer.handle_event(event)
        await consumer.handle_event(AuthSecurityEvent.model_validate(event.model_dump(mode="json"))
                                    if isinstance(event, AuthSecurityEvent)
                                    else AuthSessionRevokedEvent.model_validate(event.model_dump(mode="json")))
        assert await account.validity() == ONLY_KEPT
        assert await _recorded(event.event_id) == 1
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_new_event_after_the_duplicate_still_applies():
    """Dedup is per event_id: a real second revocation is never mistaken for a duplicate."""
    account = await _Account().seed()
    try:
        await consumer.handle_event(account.security("SESSIONS_REVOKED", sessions_revoked=True))
        await _register(account.user, "kept", uuid.uuid4())
        await consumer.handle_event(account.security("SESSIONS_REVOKED", sessions_revoked=True))
        assert await account.validity() == NONE_VALID
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_concurrent_deliveries_of_one_event_apply_it_once(monkeypatch):
    """Two consumers get the same event at once: the second waits on the first's record, then skips."""
    account = await _Account().seed()
    event = account.security("SESSIONS_REVOKED", sessions_revoked=True)
    calls = []
    original = DeviceTokenService.invalidate_all_for_user

    async def counted(self, user_id):
        calls.append(user_id)
        await asyncio.sleep(0.2)  # hold the transaction open while the duplicate arrives
        return await original(self, user_id)

    monkeypatch.setattr(DeviceTokenService, "invalidate_all_for_user", counted)
    try:
        await asyncio.gather(consumer.handle_event(event), consumer.handle_event(event))
        assert len(calls) == 1
        assert await account.validity() == NONE_VALID and await _recorded(event.event_id) == 1
    finally:
        await account.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        lambda a: a.security("PHONE_CHANGED", kept_session_id=str(a.kept), sessions_revoked=False),
        lambda a: a.security("EMAIL_CHANGED"),
        lambda a: a.security("LOGIN_FAILED"),
    ],
    ids=["first-number", "email-changed", "failed-login"],
)
async def test_events_that_end_no_session_record_nothing(event):
    account = await _Account().seed()
    built = event(account)
    try:
        await consumer.handle_event(built)
        assert await account.validity() == ALL_VALID and await _recorded(built.event_id) == 0
    finally:
        await account.delete()


# --- late first delivery (documented limit, PUSH_SESSION_VALIDATION.md "What the consumer switches off") -------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["suspension", "revoke-all"])
async def test_a_late_all_sessions_event_switches_off_a_newer_device_once_and_it_registers_again(kind):
    """An all-sessions event stored in the outbox during an outage arrives after the user signed in again: it selects
    rows by user, so the device registered from the newer session is switched off too (availability, never a
    revoked session left on). Its next registration switches it back on."""
    account = await _Account().seed()
    event = (account.ended(all_sessions=True, reason="ACCOUNT_SUSPENDED") if kind == "suspension"
             else account.security("SESSIONS_REVOKED", sessions_revoked=True))
    newer = uuid.uuid4()
    try:
        await _register(account.user, "kept", newer)  # signed in again before the event arrived
        await consumer.handle_event(event)  # first delivery, late
        assert await account.validity() == NONE_VALID
        await _register(account.user, "kept", newer)  # next launch or foreground
        assert (await account.validity())["kept"] is True
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_late_phone_change_spares_the_kept_session_but_not_a_newer_one():
    account = await _Account().seed()
    event = account.security("PHONE_CHANGED", kept_session_id=str(account.kept), sessions_revoked=True)
    try:
        await _register(account.user, "other", uuid.uuid4())  # the other phone signed in again meanwhile
        await consumer.handle_event(event)
        assert await account.validity() == ONLY_KEPT
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_late_single_session_event_never_touches_the_device_s_newer_session():
    account = await _Account().seed()
    event = account.ended(account.other)  # logout of the "other" phone's old session
    try:
        await _register(account.user, "other", uuid.uuid4())  # it signed in again meanwhile
        await consumer.handle_event(event)
        assert await account.validity() == {"kept": True, "other": True, "legacy": False}  # NULL rows, as documented
    finally:
        await account.delete()


# --- failures part-way ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rules_engine_failure_no_longer_undoes_the_invalidation(monkeypatch):
    """Before: one transaction for both, so a rules-engine error rolled the invalidation back and the message
    went to the DLQ with every device still on."""
    account = await _Account().seed()
    event = account.security("PHONE_CHANGED", kept_session_id=str(account.kept), sessions_revoked=True)

    async def broken(self, event):
        raise RuntimeError("rules engine failed")

    monkeypatch.setattr(rules_engine_service.RulesEngineService, "handle_event", broken)
    try:
        with pytest.raises(RuntimeError):
            await consumer.handle_event(event)  # -> dead-letter queue
        assert await account.validity() == ONLY_KEPT

        # An operator replays it from the DLQ once the rules engine works again: the rules run, the devices are
        # not touched again (the kept phone, meanwhile registered again, stays on).
        monkeypatch.undo()
        await _register(account.user, "kept", account.kept)
        await consumer.handle_event(event)
        assert await account.validity() == ONLY_KEPT and await _recorded(event.event_id) == 1
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_crash_part_way_records_nothing_and_the_redelivery_applies_it(monkeypatch):
    """The consumer process dies after switching devices off but before committing (simulated by an error at
    that point): the transaction rolls back, nothing is recorded, and RabbitMQ's redelivery (or the DLQ replay)
    applies the event in full."""
    account = await _Account().seed()
    event = account.ended(account.other)
    original = DeviceTokenService.invalidate_session

    async def dies_after(self, user_id, *, session_id):
        await original(self, user_id, session_id=session_id)
        raise RuntimeError("consumer killed")

    monkeypatch.setattr(DeviceTokenService, "invalidate_session", dies_after)
    try:
        with pytest.raises(RuntimeError):
            await consumer.handle_event(event)
        assert await account.validity() == ALL_VALID and await _recorded(event.event_id) == 0

        monkeypatch.undo()
        await consumer.handle_event(event)
        assert await account.validity() == {"kept": True, "other": False, "legacy": False}
        assert await _recorded(event.event_id) == 1
    finally:
        await account.delete()


def _db_blip() -> sa_exc.OperationalError:
    return sa_exc.OperationalError("SELECT 1", {}, ConnectionResetError("connection reset"))


@pytest.mark.asyncio
async def test_a_transient_database_error_is_retried_in_place(monkeypatch, no_retry_wait):
    account = await _Account().seed()
    event = account.security("SESSIONS_REVOKED", sessions_revoked=True)
    original = DeviceTokenService.invalidate_all_for_user
    failures = {"left": 2}

    async def flaky(self, user_id):
        if failures["left"]:
            failures["left"] -= 1
            raise _db_blip()
        return await original(self, user_id)

    monkeypatch.setattr(DeviceTokenService, "invalidate_all_for_user", flaky)
    try:
        await consumer.handle_event(event)  # no dead-letter
        assert await account.validity() == NONE_VALID and await _recorded(event.event_id) == 1
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_database_that_stays_down_sends_the_message_to_the_dlq_with_nothing_applied(monkeypatch, no_retry_wait):
    account = await _Account().seed()
    event = account.ended(all_sessions=True, reason="ACCOUNT_DELETED")
    attempts = []

    async def down(self, user_id):
        attempts.append(1)
        raise _db_blip()

    monkeypatch.setattr(DeviceTokenService, "invalidate_all_for_user", down)
    try:
        with pytest.raises(sa_exc.OperationalError):
            await consumer.handle_event(event)
        assert len(attempts) == len(consumer.SESSION_END_RETRY_SECONDS) + 1
        assert await account.validity() == ALL_VALID and await _recorded(event.event_id) == 0
    finally:
        await account.delete()


@pytest.mark.asyncio
async def test_a_permanent_error_is_not_retried(monkeypatch, no_retry_wait):
    account = await _Account().seed()
    attempts = []

    async def bug(self, user_id):
        attempts.append(1)
        raise ValueError("not a database problem")

    monkeypatch.setattr(DeviceTokenService, "invalidate_all_for_user", bug)
    try:
        with pytest.raises(ValueError):
            await consumer.handle_event(account.security("SESSIONS_REVOKED"))
        assert len(attempts) == 1
    finally:
        await account.delete()


# --- housekeeping -----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_records_older_than_30_days_are_pruned_as_new_ones_arrive():
    old_id, recent_id = f"old-{uuid.uuid4()}", f"recent-{uuid.uuid4()}"
    async with database.session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO notification.processed_session_events (event_id, event_name, processed_at) VALUES "
                "(:o, 'auth.session_revoked', now() - interval '31 days'), "
                "(:r, 'auth.session_revoked', now() - interval '29 days')"
            ),
            {"o": old_id, "r": recent_id},
        )
    account = await _Account().seed()
    try:
        await consumer.handle_event(account.ended(account.other))
        assert await _recorded(old_id) == 0 and await _recorded(recent_id) == 1
    finally:
        await account.delete()
        async with database.session_scope() as session:
            await session.execute(
                text("DELETE FROM notification.processed_session_events WHERE event_id = :r"), {"r": recent_id}
            )
