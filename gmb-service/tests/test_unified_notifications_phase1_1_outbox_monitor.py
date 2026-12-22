"""Unified Notifications Phase 1.1: gmb event outbox / publisher health monitoring.

Real migrated `gmb` schema through the rolled-back `db_session`; Redis is an in-memory stand-in and
the event publisher is faked. Nothing here reaches a real broker, Redis or provider, and no test
commits a row (the Phase 1 isolation guard below checks that).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text, update

from app.core.config import get_settings
from app.models.gmb_event_outbox import OUTBOX_FAILED, OUTBOX_PENDING, OUTBOX_PUBLISHED, GmbEventOutbox
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from app.services import gmb_event_outbox_monitor as monitor_mod
from app.services.gmb_event_outbox_monitor import (
    OUTCOME_PUBLISHED,
    OUTCOME_RETRY_SCHEDULED,
    PUBLISHER_STATUS_KEY,
    OutboxHealthMonitor,
    PublisherStatusTracker,
    assess,
    run_status_reporter,
    write_publisher_status,
)
from app.workers import gmb_event_publisher
from sendlo_shared.event_bus import GmbPostPublishedEvent
from sendlo_shared.utils import utcnow
from tests.fake_event_publisher import FakeEventPublisher
from tests.outbox_test_utils import committed_outbox_count

_SECRET_USER = "7d1c0e5a-0000-4000-8000-5ec2e7000001"
_SECRET_TEXT = "token=sk-live-SHOULD-NEVER-APPEAR owner@example.com"


@pytest_asyncio.fixture(autouse=True)
async def _outbox_isolation():
    """Same guard as the Phase 1 outbox tests: start from, and leave, no committed outbox rows."""
    assert await committed_outbox_count() == 0
    yield
    assert await committed_outbox_count() == 0


class MemoryRedis:
    """The two `RedisClient` calls the monitor uses, in memory. `fail` makes every call raise;
    `hang` makes every call wait forever (the monitor's own timeout must end it)."""

    def __init__(self, *, fail: bool = False, hang: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self.fail, self.hang = fail, hang
        self.writes = 0

    async def _check(self) -> None:
        if self.hang:
            await asyncio.Event().wait()
        if self.fail:
            raise ConnectionError("redis://user:pw@10.0.0.9:6379 refused")

    async def set_json(self, key, value, *, ttl_seconds=None) -> None:
        await self._check()
        self.data[key] = json.dumps(value)
        self.ttls[key] = ttl_seconds
        self.writes += 1

    async def get_json(self, key):
        await self._check()
        raw = self.data.get(key)
        return json.loads(raw) if raw is not None else None


def _settings(**overrides):
    return get_settings().model_copy(update=overrides)


def _scope(db_session):
    @contextlib.asynccontextmanager
    async def session_scope():
        yield db_session

    return session_scope


def _running_status(now: datetime, **overrides) -> dict:
    tracker = PublisherStatusTracker(started_at=now - timedelta(minutes=10))
    tracker.record_pass(at=now - timedelta(seconds=3))
    status = tracker.as_status(reported_at=now - timedelta(seconds=5))
    status.update(overrides)
    return status


async def _monitor(db_session, *, redis=None, status=None, **settings_overrides) -> OutboxHealthMonitor:
    redis = redis if redis is not None else MemoryRedis()
    if status is not None:
        await redis.set_json(PUBLISHER_STATUS_KEY, status)
    return OutboxHealthMonitor(settings=_settings(**settings_overrides), session_scope=_scope(db_session), redis=redis)


async def _row(db, *, status=OUTBOX_PENDING, created_ago=None, updated_ago=None, published_ago=None,
               user_id=None, last_error=None) -> GmbEventOutbox:
    event = GmbPostPublishedEvent(
        user_id=user_id or str(uuid.uuid4()), gmb_location_id="loc", post_id="post", schedule_id="sched"
    )
    row = GmbEventOutboxRepository(db).enqueue(event)
    await db.flush()
    now = utcnow()
    values = {"status": status, "last_error": last_error}
    if created_ago is not None:
        values["created_at"] = now - created_ago
    if updated_ago is not None:
        values["updated_at"] = now - updated_ago
    if status == OUTBOX_PUBLISHED:
        values["published_at"] = now - (published_ago or timedelta(seconds=1))
    await db.execute(update(GmbEventOutbox).where(GmbEventOutbox.id == row.id).values(**values))
    await db.flush()
    return row


# --------------------------------------------------------------------- outbox states
@pytest.mark.asyncio
async def test_empty_outbox_with_a_running_publisher_is_healthy(db_session):
    monitor = await _monitor(db_session, status=_running_status(utcnow()))
    report = await monitor.report()
    assert report["status"] == "healthy" and report["problems"] == []
    assert report["outbox"]["state"] == "empty"
    assert report["outbox"]["pending_count"] == 0 and report["outbox"]["failed_count"] == 0
    assert report["outbox"]["oldest_pending_age_seconds"] is None
    assert report["publisher"]["state"] == "running"


@pytest.mark.asyncio
async def test_empty_outbox_without_a_publisher_is_not_healthy(db_session):
    """An empty outbox alone can't prove the publisher works: no status means it isn't running."""
    report = await (await _monitor(db_session)).report()
    assert report["outbox"]["state"] == "empty"
    assert report["publisher"]["state"] == "not_reporting"
    assert report["status"] == "degraded" and report["problems"] == ["publisher_not_reporting"]


@pytest.mark.asyncio
async def test_fresh_pending_rows_are_draining_and_healthy(db_session):
    await _row(db_session)
    await _row(db_session)
    report = await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    assert report["status"] == "healthy"
    assert report["outbox"]["state"] == "draining" and report["outbox"]["pending_count"] == 2
    assert report["outbox"]["oldest_pending_age_seconds"] < 60


@pytest.mark.asyncio
async def test_old_pending_row_is_a_backlog(db_session):
    await _row(db_session, created_ago=timedelta(hours=2))
    await _row(db_session)
    report = await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    assert report["outbox"]["state"] == "backlog" and report["outbox"]["pending_count"] == 2
    assert report["outbox"]["oldest_pending_age_seconds"] >= 7200
    assert report["problems"] == ["pending_backlog"] and report["status"] == "degraded"


@pytest.mark.asyncio
async def test_recent_failed_row_degrades_and_old_one_is_only_counted(db_session):
    await _row(db_session, status=OUTBOX_FAILED, updated_ago=timedelta(days=3), last_error="x")
    report = await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    assert report["outbox"]["failed_count"] == 1 and report["outbox"]["failed_recent_count"] == 0
    assert report["status"] == "healthy"

    await _row(db_session, status=OUTBOX_FAILED, last_error="y")
    report = await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    assert report["outbox"]["failed_count"] == 2 and report["outbox"]["failed_recent_count"] == 1
    assert report["problems"] == ["failed_rows"]
    # PENDING backlog and FAILED rows are reported apart: no PENDING row exists here.
    assert report["outbox"]["pending_count"] == 0 and report["outbox"]["state"] == "empty"


@pytest.mark.asyncio
async def test_failed_threshold_is_configurable(db_session):
    await _row(db_session, status=OUTBOX_FAILED, last_error="y")
    monitor = await _monitor(db_session, status=_running_status(utcnow()), gmb_event_outbox_failed_alert_threshold=2)
    assert (await monitor.report())["status"] == "healthy"


@pytest.mark.asyncio
async def test_published_counts_and_last_publish_time(db_session):
    await _row(db_session, status=OUTBOX_PUBLISHED, published_ago=timedelta(minutes=5))
    await _row(db_session, status=OUTBOX_PUBLISHED, published_ago=timedelta(hours=3))
    report = await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    assert report["outbox"]["published_last_hour_count"] == 1
    last = datetime.fromisoformat(report["outbox"]["last_published_at"])
    assert timedelta(minutes=4) < utcnow() - last < timedelta(minutes=6)


# --------------------------------------------------------------------- publisher states
@pytest.mark.asyncio
async def test_publisher_that_stopped_reporting_is_not_reporting(db_session):
    now = utcnow()
    status = _running_status(now - timedelta(minutes=30))
    report = await (await _monitor(db_session, status=status)).report()
    assert report["publisher"]["state"] == "not_reporting"
    assert report["problems"] == ["publisher_not_reporting"]
    assert report["publisher"]["last_reported_at"] is not None  # how long ago it was last seen


@pytest.mark.asyncio
async def test_publisher_reporting_without_completed_passes_is_stalled(db_session):
    now = utcnow()
    tracker = PublisherStatusTracker(started_at=now - timedelta(hours=1))
    tracker.record_pass(at=now - timedelta(minutes=20))
    tracker.record_pass_error(OSError("db host 10.0.0.5 unreachable"), at=now - timedelta(seconds=4))
    report = await (await _monitor(db_session, status=tracker.as_status(reported_at=now))).report()
    assert report["publisher"]["state"] == "stalled"
    assert report["publisher"]["last_failed_pass_error_type"] == "OSError"
    assert report["publisher"]["consecutive_failed_passes"] == 1
    assert report["problems"] == ["publisher_stalled"]
    assert "10.0.0.5" not in json.dumps(report)


@pytest.mark.asyncio
async def test_publish_errors_with_pending_rows_are_reported(db_session):
    """RabbitMQ refusing: the publisher runs, rows wait for their retry, nothing publishes."""
    now = utcnow()
    await _row(db_session)
    status = _running_status(now, last_publish_error_at=(now - timedelta(seconds=10)).isoformat(),
                             last_publish_error_type="AMQPConnectionError")
    report = await (await _monitor(db_session, status=status)).report()
    assert report["problems"] == ["publish_errors"]
    assert report["publisher"]["last_publish_error_type"] == "AMQPConnectionError"

    status["last_publish_ok_at"] = now.isoformat()  # a later publish succeeded
    report = await (await _monitor(db_session, status=status)).report()
    assert report["status"] == "healthy"


@pytest.mark.asyncio
async def test_unreadable_publisher_status_is_unknown_not_an_error(db_session):
    report = await (await _monitor(db_session, redis=MemoryRedis(fail=True))).report()
    assert report["publisher"]["state"] == "unknown"
    assert report["problems"] == ["publisher_status_unavailable"]
    assert report["outbox"]["available"] is True  # the outbox half still answers


@pytest.mark.asyncio
async def test_hanging_redis_read_times_out(db_session, monkeypatch):
    monkeypatch.setattr(monitor_mod, "_REDIS_TIMEOUT_SECONDS", 0.05)
    report = await (await _monitor(db_session, redis=MemoryRedis(hang=True))).report()
    assert report["publisher"]["state"] == "unknown"


# --------------------------------------------------------------------- monitoring failures
@pytest.mark.asyncio
async def test_outbox_query_failure_is_reported_not_raised(db_session):
    @contextlib.asynccontextmanager
    async def broken_scope():
        raise ConnectionRefusedError("postgresql://sendlo:pw@10.0.0.7/sendlo")
        yield  # pragma: no cover

    redis = MemoryRedis()
    await redis.set_json(PUBLISHER_STATUS_KEY, _running_status(utcnow()))
    monitor = OutboxHealthMonitor(settings=_settings(), session_scope=broken_scope, redis=redis)
    report = await monitor.report()
    assert report["outbox"]["available"] is False and report["outbox"]["state"] is None
    assert report["problems"] == ["outbox_query_failed"]
    assert "10.0.0.7" not in json.dumps(report) and "pw" not in json.dumps(report["outbox"])
    assert await monitor.is_healthy() is False


@pytest.mark.asyncio
async def test_assess_failure_never_raises(db_session, monkeypatch):
    def boom(**_):
        raise RuntimeError("bug")

    monkeypatch.setattr(monitor_mod, "assess", boom)
    report = await (await _monitor(db_session)).report()
    assert report["status"] == "unknown" and report["problems"] == ["monitor_error"]


@pytest.mark.asyncio
async def test_public_health_answer_is_cached(db_session):
    calls = []
    redis = MemoryRedis()
    await redis.set_json(PUBLISHER_STATUS_KEY, _running_status(utcnow()))
    clock = [100.0]
    monitor = OutboxHealthMonitor(settings=_settings(gmb_event_outbox_health_cache_seconds=30),
                                  session_scope=_scope(db_session), redis=redis, monotonic=lambda: clock[0])
    original = monitor.report

    async def counted():
        calls.append(1)
        return await original()

    monitor.report = counted
    assert await monitor.is_healthy() is True
    assert await monitor.is_healthy() is True
    assert len(calls) == 1
    clock[0] += 31
    assert await monitor.is_healthy() is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_concurrent_public_health_calls_share_one_refresh(db_session):
    redis = MemoryRedis()
    await redis.set_json(PUBLISHER_STATUS_KEY, _running_status(utcnow()))
    monitor = OutboxHealthMonitor(settings=_settings(gmb_event_outbox_health_cache_seconds=30),
                                  session_scope=_scope(db_session), redis=redis)
    calls = []
    original = monitor.report

    async def slow():
        calls.append(1)
        await asyncio.sleep(0.05)
        return await original()

    monitor.report = slow
    assert await asyncio.gather(*(monitor.is_healthy() for _ in range(5))) == [True] * 5
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_status_write_failure_and_hang_never_raise(monkeypatch):
    tracker = PublisherStatusTracker(started_at=utcnow())
    assert await write_publisher_status(MemoryRedis(fail=True), tracker, now=utcnow()) is False
    monkeypatch.setattr(monitor_mod, "_REDIS_TIMEOUT_SECONDS", 0.05)
    assert await write_publisher_status(MemoryRedis(hang=True), tracker, now=utcnow()) is False


@pytest.mark.asyncio
async def test_status_reporter_keeps_writing_through_redis_errors_and_stops_on_cancel():
    redis = MemoryRedis(fail=True)
    tracker = PublisherStatusTracker(started_at=utcnow())
    task = asyncio.create_task(run_status_reporter(redis, tracker, interval_seconds=0.01))
    await asyncio.sleep(0.05)
    assert not task.done()  # a failing Redis did not end it
    redis.fail = False
    await asyncio.sleep(0.05)
    assert redis.writes >= 1 and redis.ttls[PUBLISHER_STATUS_KEY] > 0
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


# --------------------------------------------------------------------- no sensitive data
@pytest.mark.asyncio
async def test_report_and_status_carry_no_sensitive_data(db_session):
    await _row(db_session, user_id=_SECRET_USER, last_error=_SECRET_TEXT)
    await _row(db_session, status=OUTBOX_FAILED, user_id=_SECRET_USER, last_error=_SECRET_TEXT)
    redis = MemoryRedis()
    tracker = PublisherStatusTracker(started_at=utcnow())
    tracker.record_pass(at=utcnow())
    tracker.record_outcome(OUTCOME_RETRY_SCHEDULED, at=utcnow(), error_type="ConnectionError")
    tracker.record_pass_error(RuntimeError(_SECRET_TEXT), at=utcnow())
    await write_publisher_status(redis, tracker, now=utcnow())

    stored = redis.data[PUBLISHER_STATUS_KEY]
    report = await OutboxHealthMonitor(settings=_settings(), session_scope=_scope(db_session), redis=redis).report()
    for blob in (stored, json.dumps(report)):
        for secret in (_SECRET_USER, "sk-live", "owner@example.com", "gmb.post.published", "payload", "gmb_location_id"):
            assert secret not in blob
    assert set(json.loads(stored)) == {
        "schema_version", "reported_at", "started_at", "last_successful_pass_at", "last_failed_pass_at",
        "last_failed_pass_error_type", "consecutive_failed_passes", "last_publish_ok_at",
        "last_publish_error_at", "last_publish_error_type",
    }
    assert set(report["outbox"]) == {
        "available", "state", "pending_count", "oldest_pending_age_seconds", "failed_count",
        "failed_recent_count", "published_last_hour_count", "last_published_at",
    }


def test_a_tampered_status_cannot_smuggle_text_into_the_report():
    now = utcnow()
    status = _running_status(now, last_publish_error_type="token=abc owner@example.com",
                             last_failed_pass_error_type="x" * 200, consecutive_failed_passes="lots")
    report = assess(metrics=None, publisher_status=status, publisher_status_readable=True, now=now,
                    settings=_settings())
    assert report["publisher"]["last_publish_error_type"] is None
    assert report["publisher"]["last_failed_pass_error_type"] is None
    assert report["publisher"]["consecutive_failed_passes"] is None


# --------------------------------------------------------------------- delivery unchanged
@pytest.fixture
def routed(monkeypatch, db_session):
    class _Db:
        @contextlib.asynccontextmanager
        async def session_scope(self):
            yield db_session
            await db_session.flush()

    monkeypatch.setattr(gmb_event_publisher, "database", _Db())
    return monkeypatch


class _FailingPublisher:
    async def publish(self, event) -> None:  # noqa: ARG002
        raise ConnectionError("amqp://guest:guest@10.0.0.8 refused")


@pytest.mark.asyncio
async def test_tracker_hears_outcomes_without_changing_delivery(db_session, routed):
    row = await _row(db_session)
    fake = FakeEventPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", fake)
    tracker = PublisherStatusTracker(started_at=utcnow())

    assert await gmb_event_publisher.run_once(settings=_settings(), tracker=tracker) == 1
    await db_session.refresh(row)
    assert row.status == OUTBOX_PUBLISHED and row.publish_attempts == 1 and len(fake.published) == 1
    assert tracker.last_publish_ok_at is not None and tracker.last_publish_error_at is None


@pytest.mark.asyncio
async def test_tracker_hears_publish_errors_as_class_names_only(db_session, routed):
    row = await _row(db_session)
    routed.setattr(gmb_event_publisher, "event_publisher", _FailingPublisher())
    tracker = PublisherStatusTracker(started_at=utcnow())

    await gmb_event_publisher.run_once(settings=_settings(), tracker=tracker)
    await db_session.refresh(row)
    # the same retry the publisher always scheduled
    assert row.status == OUTBOX_PENDING and row.publish_attempts == 1 and row.next_retry_at is not None
    assert tracker.last_publish_error_type == "ConnectionError" and tracker.last_publish_ok_at is None
    assert "10.0.0.8" not in json.dumps(tracker.as_status(reported_at=utcnow()))


@pytest.mark.asyncio
async def test_a_broken_tracker_cannot_fail_a_delivered_batch(db_session, routed):
    class _Broken:
        def record_outcome(self, *a, **k):
            raise RuntimeError("monitoring bug")

    row = await _row(db_session)
    fake = FakeEventPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", fake)
    assert await gmb_event_publisher.run_once(settings=_settings(), tracker=_Broken()) == 1
    await db_session.refresh(row)
    assert row.status == OUTBOX_PUBLISHED and len(fake.published) == 1


@pytest.mark.asyncio
async def test_run_once_without_a_tracker_is_unchanged(db_session, routed):
    await _row(db_session)
    fake = FakeEventPublisher()
    routed.setattr(gmb_event_publisher, "event_publisher", fake)
    assert await gmb_event_publisher.run_once(settings=_settings()) == 1
    assert len(fake.published) == 1


def test_tracker_methods_swallow_their_own_errors():
    tracker = PublisherStatusTracker(started_at=utcnow())
    tracker.record_outcome(OUTCOME_PUBLISHED, at=utcnow())
    tracker.record_pass(at=utcnow())
    tracker.consecutive_failed_passes = None  # corrupt it: += must not raise out
    tracker.record_pass_error(ValueError("x"), at=utcnow())


@pytest.mark.asyncio
async def test_monitoring_reads_change_no_row(db_session):
    pending = await _row(db_session)
    failed = await _row(db_session, status=OUTBOX_FAILED, last_error="e")
    for r in (pending, failed):
        await db_session.refresh(r)
    before = [(r.status, r.publish_attempts, r.next_retry_at, r.updated_at) for r in (pending, failed)]
    await (await _monitor(db_session, status=_running_status(utcnow()))).report()
    for r in (pending, failed):
        await db_session.refresh(r)
    assert [(r.status, r.publish_attempts, r.next_retry_at, r.updated_at) for r in (pending, failed)] == before


# --------------------------------------------------------------------- query plans
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "index"),
    [
        ("SELECT count(*), min(created_at) FROM gmb.gmb_event_outbox WHERE status = 'PENDING'",
         "ix_gmb_event_outbox_pending"),
        ("SELECT count(*) FROM gmb.gmb_event_outbox WHERE status = 'PUBLISHED' AND published_at >= now()",
         "ix_gmb_event_outbox_published_at"),
        ("SELECT max(published_at) FROM gmb.gmb_event_outbox WHERE status = 'PUBLISHED'",
         "ix_gmb_event_outbox_published_at"),
    ],
)
async def test_pending_and_published_reads_can_use_their_partial_indexes(db_session, sql, index):
    """On an empty test table the planner prefers a scan, so scans are switched off to prove the
    predicates match the partial indexes."""
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(r[0] for r in (await db_session.execute(text(f"EXPLAIN {sql}"))).all())
    assert index in plan


# --------------------------------------------------------------------- HTTP surface
class _FakeMonitor:
    def __init__(self, report: dict, healthy: bool) -> None:
        self._report, self._healthy = report, healthy

    async def report(self) -> dict:
        return self._report

    async def is_healthy(self) -> bool:
        return self._healthy


def test_internal_endpoint_requires_the_service_credential_and_returns_the_report():
    """No lifespan (`TestClient` outside `with`) and a fake monitor: this test touches neither the
    process-wide database engine nor the Redis client, so it can't disturb later tests' event loops."""
    from app.api.deps import get_outbox_health_monitor
    from app.main import app

    now = utcnow()
    canned = assess(metrics=None, publisher_status=_running_status(now), publisher_status_readable=True, now=now,
                    settings=_settings())
    app.dependency_overrides[get_outbox_health_monitor] = lambda: _FakeMonitor(canned, False)
    try:
        client = TestClient(app)
        path = "/api/v1/internal/gmb/event-outbox/health"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.get(path, headers={"Authorization": f"Bearer {get_settings().admin_service_credential}"})
        assert ok.status_code == 200
        assert ok.json()["data"]["problems"] == ["outbox_query_failed"]
    finally:
        app.dependency_overrides.pop(get_outbox_health_monitor, None)


async def _ok() -> bool:
    return True


@pytest.mark.asyncio
async def test_public_health_adds_only_a_boolean(monkeypatch):
    import app.main as main

    monkeypatch.setattr(main.database, "check_connection", _ok)
    monkeypatch.setattr(main.redis_client, "check_connection", _ok)
    monkeypatch.setattr(main, "get_outbox_health_monitor", lambda: _FakeMonitor({"secret": _SECRET_TEXT}, False))
    dependencies = await main.health_check()
    assert dependencies["outbox_publishing"] is False
    assert all(isinstance(value, bool) for value in dependencies.values())

    monkeypatch.setattr(main, "get_outbox_health_monitor", lambda: _FakeMonitor({}, True))
    assert (await main.health_check())["outbox_publishing"] is True


@pytest.mark.asyncio
async def test_public_health_survives_a_broken_monitor(monkeypatch):
    import app.main as main

    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "get_outbox_health_monitor", broken)
    assert await main._outbox_publishing_healthy() is False
