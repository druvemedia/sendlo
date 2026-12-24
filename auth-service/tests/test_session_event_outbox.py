"""M-A Phase 2: session-ending events survive a RabbitMQ outage.

With `SESSION_REVOCATION_EVENTS_ENABLED` on, a revocation records its events in
`auth.session_event_outbox` in its own transaction, and
`auth-session-event-publisher` publishes them, retrying until RabbitMQ accepts
and routes each one. Covers:

- the revocation never depends on RabbitMQ (logout and "sign out everywhere"
  succeed with the broker down) and the event is kept;
- the event and the revocation are written by the same transaction (same
  Postgres `xmin`);
- broker down, unroutable (no consumer queue yet), timeout: kept and retried
  with backoff, never dropped; published unchanged (same `event_id`) once the
  broker is back, then deleted;
- a crash between publishing and deleting republishes the same `event_id`
  (consumers dedupe on it: notification-service/tests/test_session_event_idempotency.py);
- two publishers never send the same row at once, and a publisher waiting for
  RabbitMQ locks only the row it is publishing (one transaction per row);
- a broker outage ends the pass after one timeout instead of one per row, and
  a pass cancelled while waiting (shutdown) loses nothing;
- a row that cannot be rebuilt is kept as FAILED and reported, not deleted;
- the backlog log, and waiting for a broker that is down at start-up;
- a purged account's last event is still published.

Real app and Postgres; the broker is a fake.
"""

import asyncio
import logging
import time
import uuid

import pytest

from app.core.config import get_settings
from app.core.external_clients import avatar_purge_storage
from app.workers import session_event_publisher as publisher
from sendlo_shared.database import Database
from sendlo_shared.event_bus import AuthSecurityEvent, AuthSessionRevokedEvent, EventPublisher
from sendlo_shared.rabbitmq import UnroutableMessageError
from tests.test_account_deletion_api import _admin_headers
from tests.test_auth_api import _register_full_via_api, _unique_phone
from tests.test_otp_only_auth import _bearer, _sql, captured, client, redis_sync  # noqa: F401 - fixtures
from tests.test_session_revocation_events import _outboxed, _query, _session, _sid, _uid, switch_on  # noqa: F401

settings = get_settings()
A = "/api/v1/auth"


class _Broker:
    """Stands in for RabbitMQ behind the publisher's `event_publisher.publish`."""

    def __init__(self) -> None:
        self.mode = "up"  # up | down | unroutable | hang
        self.published: list = []
        self.calls: list[dict] = []

    async def publish(self, event, *, require_route: bool = False) -> None:
        if not require_route:
            return  # the API's own direct events (sign-in, capability): the shared publisher, not this worker
        self.calls.append({"event_id": event.event_id, "require_route": require_route})
        if self.mode == "down":
            raise ConnectionError("broker unavailable")
        if self.mode == "unroutable":
            raise UnroutableMessageError("no queue bound")
        if self.mode == "hang":
            await asyncio.sleep(3600)
        self.published.append(event)


@pytest.fixture
def broker(monkeypatch):
    fake = _Broker()
    monkeypatch.setattr(publisher.event_publisher, "publish", fake.publish)
    return fake


@pytest.fixture(autouse=True)
def empty_outbox():
    _query("DELETE FROM auth.session_event_outbox")
    yield
    _query("DELETE FROM auth.session_event_outbox")


def _pass(monkeypatch, **settings_overrides) -> list[str]:
    """One publisher pass, on a fresh engine bound to this event loop."""
    for name, value in settings_overrides.items():
        monkeypatch.setattr(settings, name, value)

    async def run():
        db = Database(settings.database_url, pool_size=2, max_overflow=2)
        monkeypatch.setattr(publisher, "database", db)
        try:
            return await publisher.run_once(settings=settings)
        finally:
            await db.dispose()

    return asyncio.run(run())


def _rows() -> list[dict]:
    return [
        {"event_name": n, "status": st, "attempts": a, "last_error": e, "due_in": d}
        for n, st, a, e, d in _query(
            "SELECT event_name, status, publish_attempts, last_error, "
            "EXTRACT(EPOCH FROM (next_retry_at - now())) FROM auth.session_event_outbox ORDER BY seq"
        )
    ]


def _make_due() -> None:
    _query("UPDATE auth.session_event_outbox SET next_retry_at = now() - interval '1 second'")


def _broker_down_for_requests(monkeypatch) -> None:
    """The API process can't reach RabbitMQ either (only events the request still publishes directly hit this)."""
    async def down(self, event, *args, **kwargs):
        if isinstance(event, (AuthSecurityEvent, AuthSessionRevokedEvent)):
            raise ConnectionError("broker unavailable")

    monkeypatch.setattr(EventPublisher, "publish", down)


# --- the revocation never depends on RabbitMQ -----------------------------------------------------------------


def test_logout_with_the_broker_down_keeps_the_event_and_publishes_it_after_recovery(
    client, captured, redis_sync, monkeypatch, switch_on, broker
):
    tokens = _session(client, captured, redis_sync, _unique_phone())
    _broker_down_for_requests(monkeypatch)

    assert client.post(f"{A}/logout", headers=_bearer(tokens)).status_code == 200
    assert _sql("SELECT revoked_at IS NOT NULL FROM auth.sessions WHERE id = :s", s=uuid.UUID(_sid(tokens)))
    [stored] = _outboxed()
    assert isinstance(stored, AuthSessionRevokedEvent) and stored.session_id == _sid(tokens)

    # The publisher can't reach the broker either: kept, retried later.
    broker.mode = "down"
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]
    [row] = _rows()
    assert row["status"] == "PENDING" and row["attempts"] == 1 and row["last_error"] == "ConnectionError"
    assert 0 < row["due_in"] <= publisher.RETRY_BASE_SECONDS
    assert _pass(monkeypatch) == []  # not due yet: no hammering of a dead broker

    # Broker back: published unchanged, exactly once, then removed.
    broker.mode = "up"
    _make_due()
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED]
    [sent] = broker.published
    assert sent.event_id == stored.event_id and sent.session_id == _sid(tokens) and sent.reason == "LOGOUT"
    assert broker.calls[-1]["require_route"] is True
    assert _rows() == []
    assert _pass(monkeypatch) == [] and len(broker.published) == 1


def test_sign_out_everywhere_succeeds_with_the_broker_down(client, captured, redis_sync, monkeypatch, switch_on):
    """Before the outbox, the request published SESSIONS_REVOKED itself: with the broker down it failed after
    the sessions were already revoked, and the event was lost."""
    phone = _unique_phone()
    _session(client, captured, redis_sync, phone)
    tokens = _session(client, captured, redis_sync, phone)
    _broker_down_for_requests(monkeypatch)

    assert client.post(f"{A}/sessions/revoke-all", headers=_bearer(tokens)).status_code == 200
    assert _sql(
        "SELECT count(*) FROM auth.sessions WHERE user_id = :u AND revoked_at IS NULL", u=uuid.UUID(_uid(tokens))
    ) == 0
    [stored] = _outboxed()
    assert stored.action == "SESSIONS_REVOKED" and stored.sessions_revoked is True


def test_with_the_switch_off_nothing_is_recorded(client, captured, redis_sync, monkeypatch):
    """Off (the default): the outbox is not used and events are published by the request, exactly as before."""
    published = []

    async def capture(self, event, *args, **kwargs):
        published.append(event)

    monkeypatch.setattr(EventPublisher, "publish", capture)
    tokens = _session(client, captured, redis_sync, _unique_phone())
    assert client.post(f"{A}/sessions/revoke-all", headers=_bearer(tokens)).status_code == 200
    assert client.post(f"{A}/logout", headers=_bearer(tokens)).status_code == 200

    assert _outboxed() == []
    assert [e.action for e in published if isinstance(e, AuthSecurityEvent)] == ["SESSIONS_REVOKED"]
    assert not any(isinstance(e, AuthSessionRevokedEvent) for e in published)


@pytest.mark.parametrize("path", ["logout", "revoke-all"])
def test_the_event_is_written_by_the_revocation_s_own_transaction(client, captured, redis_sync, switch_on, path):
    """Postgres stamps every row a transaction writes with that transaction's id (`xmin`): the revoked session
    and its outbox row carry the same one, so neither can exist without the other."""
    tokens = _session(client, captured, redis_sync, _unique_phone())
    assert client.post(f"{A}/{'logout' if path == 'logout' else 'sessions/revoke-all'}", headers=_bearer(tokens)).status_code == 200

    [(session_xid,)] = _query("SELECT xmin::text FROM auth.sessions WHERE id = :s", s=uuid.UUID(_sid(tokens)))
    [(outbox_xid,)] = _query("SELECT xmin::text FROM auth.session_event_outbox")
    assert session_xid == outbox_xid


def test_a_purged_account_s_last_event_is_still_published(client, captured, monkeypatch, switch_on, broker):
    async def no_objects(*args, **kwargs):
        return None

    monkeypatch.setattr(avatar_purge_storage, "delete_prefix_strict", no_objects)
    tokens, _, _ = _register_full_via_api(client, captured)
    user_id = _uid(tokens)

    assert client.delete(f"/api/v1/internal/users/{user_id}/purge", headers=_admin_headers()).status_code == 200
    assert _sql("SELECT count(*) FROM auth.users WHERE id = :u", u=uuid.UUID(user_id)) == 0

    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED]
    [sent] = broker.published
    assert sent.user_id == user_id and sent.all_sessions is True and sent.reason == "HARD_DELETED"


# --- retries, never dropped -----------------------------------------------------------------------------------


def _enqueue(n: int = 1, **fields) -> list[AuthSessionRevokedEvent]:
    events = [
        AuthSessionRevokedEvent(user_id=str(uuid.uuid4()), session_id=str(uuid.uuid4()), reason="LOGOUT", **fields)
        for _ in range(n)
    ]

    async def run():
        db = Database(settings.database_url, pool_size=1, max_overflow=0)
        try:
            async with db.session_scope() as session:
                from app.repositories.session_event_outbox_repository import SessionEventOutboxRepository

                for event in events:
                    SessionEventOutboxRepository(session).enqueue(event)
        finally:
            await db.dispose()

    asyncio.run(run())
    return events


@pytest.mark.parametrize("mode", ["unroutable", "down"])
def test_an_event_nothing_can_receive_yet_is_retried_with_backoff_until_it_can(monkeypatch, broker, mode):
    """`unroutable`: no consumer queue is bound yet (e.g. the switch was turned on before notification-service
    was deployed). The broker would confirm and silently discard it; `require_route` makes that an error."""
    [event] = _enqueue()
    broker.mode = mode
    delays = []
    for _ in range(6):
        _make_due()
        assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]
        delays.append(round(_rows()[0]["due_in"]))
    assert delays == [5, 10, 20, 40, 60, 60]  # capped, never given up
    assert _rows()[0]["status"] == "PENDING" and _rows()[0]["attempts"] == 6

    broker.mode = "up"
    _make_due()
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED]
    assert [e.event_id for e in broker.published] == [event.event_id] and _rows() == []


def test_a_publish_that_hangs_is_given_up_and_retried(monkeypatch, broker):
    monkeypatch.setattr(publisher, "PUBLISH_TIMEOUT_SECONDS", 0.2)
    _enqueue()
    broker.mode = "hang"
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]
    assert _rows()[0]["last_error"] == "TimeoutError"


def test_a_crash_after_publishing_republishes_the_same_event_id(monkeypatch, broker):
    """Published, but the row's delete never committed (crash, database gone): on the next pass the same event
    goes out again with the same `event_id`. At least once, never zero times."""
    [event] = _enqueue()
    from app.repositories.session_event_outbox_repository import SessionEventOutboxRepository

    original = SessionEventOutboxRepository.delete_published

    async def crash(self, row):
        raise ConnectionError("database connection lost")

    monkeypatch.setattr(SessionEventOutboxRepository, "delete_published", crash)
    with pytest.raises(ConnectionError):
        _pass(monkeypatch)
    assert _rows()[0]["status"] == "PENDING"  # the pass rolled back: still there

    monkeypatch.setattr(SessionEventOutboxRepository, "delete_published", original)
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED]
    assert [e.event_id for e in broker.published] == [event.event_id, event.event_id]
    assert _rows() == []


def test_two_publishers_never_send_the_same_row(monkeypatch, broker):
    events = _enqueue(6)
    original = broker.publish

    async def slow(event, *, require_route=False):
        await asyncio.sleep(0.05)
        await original(event, require_route=require_route)

    monkeypatch.setattr(publisher.event_publisher, "publish", slow)

    async def run():
        db = Database(settings.database_url, pool_size=4, max_overflow=0)
        monkeypatch.setattr(publisher, "database", db)
        try:
            return await asyncio.gather(publisher.run_once(settings=settings), publisher.run_once(settings=settings))
        finally:
            await db.dispose()

    first, second = asyncio.run(run())
    assert len(first) + len(second) == 6
    assert sorted(e.event_id for e in broker.published) == sorted(e.event_id for e in events)
    assert _rows() == []


def test_oldest_first(monkeypatch, broker):
    events = _enqueue(3)
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED] * 3
    assert [e.event_id for e in broker.published] == [e.event_id for e in events]


@pytest.mark.parametrize(
    ("event_name", "payload"),
    [("auth.session_revoked", '{"user_id": "u", "reason": "LOGOUT"}'), ("auth.no_such_event", "{}")],
    ids=["invalid-payload", "unknown-event"],
)
def test_a_row_that_can_never_be_published_is_kept_as_failed_and_reported(monkeypatch, broker, caplog, event_name, payload):
    _query(
        "INSERT INTO auth.session_event_outbox (id, event_id, event_name, payload) "
        "VALUES (:id, :e, :n, CAST(:p AS jsonb))",
        id=uuid.uuid4(), e=str(uuid.uuid4()), n=event_name, p=payload,
    )
    [good] = _enqueue()
    with caplog.at_level(logging.WARNING):
        assert sorted(_pass(monkeypatch)) == sorted([publisher.OUTCOME_FAILED, publisher.OUTCOME_PUBLISHED])
    assert [e.event_id for e in broker.published] == [good.event_id]  # one bad row blocks nothing
    [row] = _rows()
    assert row["status"] == "FAILED"  # kept for an operator
    assert any(r.message == "session_event_outbox.unpublishable" for r in caplog.records)

    async def backlog():
        db = Database(settings.database_url, pool_size=1, max_overflow=0)
        monkeypatch.setattr(publisher, "database", db)
        try:
            return await publisher.log_backlog(settings=settings)
        finally:
            await db.dispose()

    caplog.clear()
    with caplog.at_level(logging.INFO):
        record = asyncio.run(backlog())
    assert record["failed_count"] == 1
    [logged] = [r for r in caplog.records if r.message == "session_event_outbox.backlog"]
    assert logged.levelno == logging.WARNING


def test_the_backlog_warns_once_the_oldest_event_is_stale(monkeypatch, caplog):
    _enqueue(2)

    async def backlog():
        db = Database(settings.database_url, pool_size=1, max_overflow=0)
        monkeypatch.setattr(publisher, "database", db)
        try:
            return await publisher.log_backlog(settings=settings)
        finally:
            await db.dispose()

    with caplog.at_level(logging.INFO):
        fresh = asyncio.run(backlog())
    assert fresh["pending_count"] == 2 and fresh["failed_count"] == 0
    assert [r.levelno for r in caplog.records if r.message == "session_event_outbox.backlog"] == [logging.INFO]

    _query("UPDATE auth.session_event_outbox SET created_at = now() - interval '10 minutes'")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        stale = asyncio.run(backlog())
    assert stale["oldest_pending_age_seconds"] >= 600
    assert [r.levelno for r in caplog.records if r.message == "session_event_outbox.backlog"] == [logging.WARNING]
    # Counts and an age only: no user, session or event id in the record.
    assert set(stale) == {"pending_count", "oldest_pending_age_seconds", "failed_count"}


def test_a_broker_down_at_start_up_is_waited_for(monkeypatch):
    attempts = {"n": 0}

    async def connect():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ConnectionError("broker unavailable")

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(publisher.rabbitmq_client, "connect", connect)
    monkeypatch.setattr(publisher, "shutdown_sleep", no_wait)
    asyncio.run(publisher._connect())
    assert attempts["n"] == 3


def test_retry_backoff_constants_stay_short():
    """A revocation event must reach its consumers within about a minute of the broker coming back."""
    assert publisher.RETRY_BASE_SECONDS == 5 and publisher.RETRY_MAX_SECONDS == 60


# --- a broker outage costs one timeout per pass, not one per row ---------------------------------------------


def test_a_hanging_broker_ends_the_pass_after_one_timeout_not_one_per_row(monkeypatch, broker):
    """A robust connection that is reconnecting holds every publish until the timeout. Before: each row of the
    batch waited its own timeout inside one transaction (100 rows x 10 s). Now the pass ends after the first."""
    monkeypatch.setattr(publisher, "PUBLISH_TIMEOUT_SECONDS", 0.3)
    _enqueue(5)
    broker.mode = "hang"
    started = time.monotonic()
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]
    assert time.monotonic() - started < 0.3 * 2.5  # one timeout, not five
    rows = _rows()
    assert [r["attempts"] for r in rows] == [1, 0, 0, 0, 0] and {r["status"] for r in rows} == {"PENDING"}
    assert rows[0]["last_error"] == "TimeoutError"


def test_a_broker_that_is_down_is_tried_once_per_pass_and_order_is_kept_after_recovery(monkeypatch, broker):
    events = _enqueue(4)
    broker.mode = "down"
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY]  # the next due row: none waits behind a whole batch
    assert [r["attempts"] for r in _rows()] == [1, 1, 0, 0]

    broker.mode = "up"
    _make_due()
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED] * 4
    assert [e.event_id for e in broker.published] == [e.event_id for e in events]  # oldest first, same ids
    assert _rows() == []


def test_unroutable_is_an_answer_about_one_event_so_the_pass_goes_on(monkeypatch, broker):
    _enqueue(3)
    broker.mode = "unroutable"
    assert _pass(monkeypatch) == [publisher.OUTCOME_RETRY] * 3
    assert [r["attempts"] for r in _rows()] == [1, 1, 1]


def test_a_publisher_waiting_for_the_broker_locks_only_the_row_it_is_publishing(monkeypatch, broker):
    """Publisher A is stuck on the oldest row; publisher B, running meanwhile, publishes every other row."""
    events = _enqueue(4)
    stuck = events[0].event_id
    monkeypatch.setattr(publisher, "PUBLISH_TIMEOUT_SECONDS", 1.0)
    original = broker.publish

    async def stuck_on_one(event, *, require_route=False):
        if require_route and event.event_id == stuck:
            await asyncio.sleep(3600)
        await original(event, require_route=require_route)

    monkeypatch.setattr(publisher.event_publisher, "publish", stuck_on_one)

    async def run():
        db = Database(settings.database_url, pool_size=4, max_overflow=0)
        monkeypatch.setattr(publisher, "database", db)
        try:
            first = asyncio.create_task(publisher.run_once(settings=settings))
            await asyncio.sleep(0.2)  # A now holds the oldest row while it waits for the broker
            second = await publisher.run_once(settings=settings)
            a_still_waiting = not first.done()
            return await first, second, a_still_waiting
        finally:
            await db.dispose()

    first, second, a_still_waiting = asyncio.run(run())
    assert a_still_waiting and second == [publisher.OUTCOME_PUBLISHED] * 3
    assert [e.event_id for e in broker.published] == [e.event_id for e in events[1:]]
    assert first == [publisher.OUTCOME_RETRY]
    [row] = _rows()
    assert row["attempts"] == 1 and row["status"] == "PENDING"


def test_a_pass_cancelled_while_waiting_for_the_broker_loses_nothing(monkeypatch, broker):
    """Shutdown cancels a pass that is waiting on RabbitMQ: that row's transaction rolls back, the row stays."""
    [event] = _enqueue()
    broker.mode = "hang"

    async def run():
        db = Database(settings.database_url, pool_size=2, max_overflow=0)
        monkeypatch.setattr(publisher, "database", db)
        try:
            task = asyncio.create_task(publisher.run_once(settings=settings))
            await asyncio.sleep(0.2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await db.dispose()

    asyncio.run(run())
    [row] = _rows()
    assert row["status"] == "PENDING" and row["attempts"] == 0
    broker.mode = "up"
    assert _pass(monkeypatch) == [publisher.OUTCOME_PUBLISHED]
    assert [e.event_id for e in broker.published] == [event.event_id]
