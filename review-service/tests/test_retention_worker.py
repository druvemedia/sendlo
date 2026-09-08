"""Tests for `app/workers/retention_worker.py`.

`run_once` drives the module-singleton `database` engine (its own
connection), so — like `test_outbox_publisher.py` — each test wraps its
whole async body in one `asyncio.run` loop, commits real rows, asserts,
then wipes and disposes the engine before the loop closes.
"""

import asyncio
import os
import secrets
import signal
import subprocess
import sys
import time
import uuid
from datetime import timedelta

from sqlalchemy import text, update

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from app.models.review_session import ReviewSession
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.workers import retention_worker as worker
from sendlo_shared.event_bus import ReviewRatingSelectedEvent
from sendlo_shared.utils import utcnow


def _event() -> ReviewRatingSelectedEvent:
    return ReviewRatingSelectedEvent(
        business_id=str(uuid.uuid4()),
        location_id=str(uuid.uuid4()),
        campaign_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        rating=5,
        route="GOOGLE",
    )


async def _wipe_outbox() -> None:
    async with database.session_scope() as s:
        await s.execute(ReviewOutbox.__table__.delete())


async def _seed_published(n: int, *, processed_days_ago: int) -> None:
    async with database.session_scope() as s:
        repo = ReviewOutboxRepository(s)
        for _ in range(n):
            row = await repo.enqueue(_event())
            await s.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id == row.id)
                .values(
                    processing_status=OutboxStatus.PUBLISHED,
                    processed_at=utcnow() - timedelta(days=processed_days_ago),
                )
            )


# ----------------------------------------------------------------------
# Outbox prune path (FK-free)
# ----------------------------------------------------------------------
def test_run_once_prunes_old_published_outbox():
    async def impl():
        await _wipe_outbox()
        await _seed_published(3, processed_days_ago=30)
        await _seed_published(2, processed_days_ago=1)  # too recent

        stats = await worker.run_once()

        async with database.session_scope() as s:
            remaining = list(await s.scalars(text("SELECT id FROM review.review_outbox")))
        await _wipe_outbox()
        await database.dispose()
        return stats, len(remaining)

    stats, remaining = asyncio.run(impl())
    assert stats.outbox_pruned == 3
    assert remaining == 2


def test_run_once_prunes_old_generation_attempts():
    """PH-1-E: the retention worker's third pass deletes aged
    `questionnaire_generation_attempts` rows in bounded batches and leaves
    recent ones."""
    async def impl():
        niche_id, svc_id = uuid.uuid4(), uuid.uuid4()
        async with database.session_scope() as s:
            await s.execute(text("DELETE FROM review.questionnaire_generation_attempts"))
            await s.execute(
                text(
                    "INSERT INTO review.niches (id, slug, name, is_active) "
                    "VALUES (:id, :slug, 'PH1E', true)"
                ),
                {"id": str(niche_id), "slug": f"ph1e-{niche_id.hex[:8]}"},
            )
            await s.execute(
                text(
                    "INSERT INTO review.services (id, niche_id, slug, name, position, is_active) "
                    "VALUES (:id, :n, :slug, 'Svc', 0, true)"
                ),
                {"id": str(svc_id), "n": str(niche_id), "slug": f"svc-{svc_id.hex[:8]}"},
            )
            for age in (120, 200, 365):  # old
                await s.execute(
                    text(
                        "INSERT INTO review.questionnaire_generation_attempts "
                        "(id, service_id, status, provider, model, provider_attempts, created_at, updated_at, finished_at) "
                        "VALUES (gen_random_uuid(), :svc, 'SUCCEEDED', 'openai', 'm', 1, "
                        "now() - make_interval(days => :d), now(), now())"
                    ),
                    {"svc": str(svc_id), "d": age},
                )
            for _ in range(2):  # recent
                await s.execute(
                    text(
                        "INSERT INTO review.questionnaire_generation_attempts "
                        "(id, service_id, status, provider, model, provider_attempts, created_at, updated_at, finished_at) "
                        "VALUES (gen_random_uuid(), :svc, 'FAILED', 'openai', 'm', 0, "
                        "now() - make_interval(days => 2), now(), now())"
                    ),
                    {"svc": str(svc_id)},
                )

        stats = await worker.run_once()

        async with database.session_scope() as s:
            remaining = len(
                list(
                    await s.scalars(
                        text("SELECT id FROM review.questionnaire_generation_attempts")
                    )
                )
            )
            await s.execute(
                text("DELETE FROM review.questionnaire_generation_attempts WHERE service_id = :s"),
                {"s": str(svc_id)},
            )
            await s.execute(text("DELETE FROM review.services WHERE id = :id"), {"id": str(svc_id)})
            await s.execute(text("DELETE FROM review.niches WHERE id = :id"), {"id": str(niche_id)})
        await database.dispose()
        return stats, remaining

    stats, remaining = asyncio.run(impl())
    assert stats.generation_attempts_pruned == 3
    assert remaining == 2


def test_run_once_respects_max_batches_per_tick():
    async def impl():
        await _wipe_outbox()
        await _seed_published(5, processed_days_ago=30)

        small = get_settings().model_copy(
            update={"retention_batch_size": 1, "retention_max_batches_per_tick": 2}
        )
        first = await worker.run_once(settings=small)
        second = await worker.run_once(settings=small)
        third = await worker.run_once(settings=small)

        await _wipe_outbox()
        await database.dispose()
        return first.outbox_pruned, second.outbox_pruned, third.outbox_pruned

    a, b, c = asyncio.run(impl())
    assert (a, b, c) == (2, 2, 1)


def test_batch_failure_is_isolated(monkeypatch):
    async def impl():
        await _wipe_outbox()
        await _seed_published(4, processed_days_ago=30)

        small = get_settings().model_copy(
            update={"retention_batch_size": 1, "retention_max_batches_per_tick": 10}
        )

        real = worker.RetentionRepository.delete_published_outbox
        calls = {"n": 0}

        async def flaky(self, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return await real(self, **kw)

        monkeypatch.setattr(worker.RetentionRepository, "delete_published_outbox", flaky)

        stats = await worker.run_once(settings=small)  # must not raise

        async with database.session_scope() as s:
            remaining = len(list(await s.scalars(text("SELECT id FROM review.review_outbox"))))
        await _wipe_outbox()
        await database.dispose()
        return stats.outbox_pruned, remaining

    pruned, remaining = asyncio.run(impl())
    assert pruned == 1  # first batch committed
    assert remaining == 3  # failing batch rolled back, rest untouched this tick


# ----------------------------------------------------------------------
# Redaction path (needs a committed FK graph; cleaned via businesses cascade)
# ----------------------------------------------------------------------
def test_run_once_redacts_aged_session_end_to_end():
    async def impl():
        biz_id = uuid.uuid4()
        async with database.session_scope() as s:
            await s.execute(
                text(
                    "INSERT INTO review.businesses (id, user_id, name, is_active) "
                    "VALUES (:id, :uid, 'RC7 WK', true)"
                ),
                {"id": str(biz_id), "uid": str(uuid.uuid4())},
            )
            loc_id = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO review.locations (id, business_id, name, is_active) "
                    "VALUES (:id, :b, 'L', true)"
                ),
                {"id": str(loc_id), "b": str(biz_id)},
            )
            camp_id = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO review.campaigns (id, location_id, name, public_token, is_active) "
                    "VALUES (:id, :l, 'C', :tok, true)"
                ),
                {"id": str(camp_id), "l": str(loc_id), "tok": secrets.token_urlsafe(16)},
            )
            sess_id = uuid.uuid4()
            old = utcnow() - timedelta(days=200)
            await s.execute(
                text(
                    "INSERT INTO review.review_sessions "
                    "(id, campaign_id, session_token, state, started_at, expires_at, ip_hash) "
                    "VALUES (:id, :c, :tok, 'STARTED', :old, :exp, 'deadbeef')"
                ),
                {
                    "id": str(sess_id),
                    "c": str(camp_id),
                    "tok": secrets.token_urlsafe(24),
                    "old": old,
                    "exp": old + timedelta(hours=24),
                },
            )

        stats = await worker.run_once()

        async with database.session_scope() as s:
            row = await s.get(ReviewSession, sess_id)
            redacted = (row.redacted_at is not None, row.session_token, row.ip_hash)
            await s.execute(
                text("DELETE FROM review.businesses WHERE id = :id"), {"id": str(biz_id)}
            )
        await database.dispose()
        return stats.sessions_redacted, redacted

    n, (marked, token, ip_hash) = asyncio.run(impl())
    assert n == 1
    assert marked is True
    assert token == ""
    assert ip_hash is None


# ----------------------------------------------------------------------
# run_forever lifecycle
# ----------------------------------------------------------------------
def test_run_forever_starts_heartbeat_and_stops_cleanly():
    async def impl():
        import os

        from sendlo_shared.health import DEFAULT_HEARTBEAT_PATH

        try:
            os.remove(DEFAULT_HEARTBEAT_PATH)
        except FileNotFoundError:
            pass

        fast = get_settings().model_copy(update={"retention_poll_interval_seconds": 0.1})
        import app.core.config as cfg

        cfg.get_settings.cache_clear()
        # patch the module-level get_settings the worker calls
        orig = worker.get_settings
        worker.get_settings = lambda: fast
        task = asyncio.create_task(worker.run_forever())
        try:
            await asyncio.sleep(0.5)
            beat_exists = os.path.exists(DEFAULT_HEARTBEAT_PATH)
        finally:
            worker.get_settings = orig
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await database.dispose()
        return beat_exists

    assert asyncio.run(impl()) is True


def test_heartbeat_reflects_database_health_and_recovers():
    """RC-8: `run_heartbeat(is_healthy=database.check_connection)` — the
    heartbeat file must NOT be touched while Postgres is reported
    unreachable, and must resume being touched once it recovers. Two
    short-lived `run_forever()` runs (rather than one long one spanning a
    real 15s heartbeat interval) so the test stays fast."""

    async def impl():
        import os

        from sendlo_shared.health import DEFAULT_HEARTBEAT_PATH

        def _reset_heartbeat_file():
            try:
                os.remove(DEFAULT_HEARTBEAT_PATH)
            except FileNotFoundError:
                pass

        fast = get_settings().model_copy(update={"retention_poll_interval_seconds": 0.1})
        orig_get_settings = worker.get_settings
        orig_check_connection = worker.database.check_connection
        worker.get_settings = lambda: fast

        async def _unhealthy() -> bool:
            return False

        async def _healthy() -> bool:
            return True

        # --- tick with Postgres reported unreachable ---
        _reset_heartbeat_file()
        worker.database.check_connection = _unhealthy
        task = asyncio.create_task(worker.run_forever())
        try:
            await asyncio.sleep(0.5)
            unhealthy_touched = os.path.exists(DEFAULT_HEARTBEAT_PATH)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        # --- recovery: Postgres reachable again ---
        _reset_heartbeat_file()
        worker.database.check_connection = _healthy
        task = asyncio.create_task(worker.run_forever())
        try:
            await asyncio.sleep(0.5)
            recovered_touched = os.path.exists(DEFAULT_HEARTBEAT_PATH)
        finally:
            worker.get_settings = orig_get_settings
            worker.database.check_connection = orig_check_connection
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        await database.dispose()
        return unhealthy_touched, recovered_touched

    unhealthy_touched, recovered_touched = asyncio.run(impl())
    assert unhealthy_touched is False
    assert recovered_touched is True


# ----------------------------------------------------------------------
# RC-9: graceful SIGTERM handling
#
# Spawned as a genuine, separate OS process — the same way this worker
# actually receives `SIGTERM` in production (`docker stop` signals the
# *container's* process, never the API/test process). An in-process
# `os.kill(os.getpid(), ...)` variant was tried first and works, but an
# asyncpg connection opened by this same pytest process's long-lived
# `run_forever()` task can — rarely, and not necessarily during *this*
# test's own execution — leave the module-singleton `database` connection
# pool other tests in this session share in a bad state (a class of
# asyncio/asyncpg cross-loop hazard, not a defect in the SIGTERM handling
# itself). A real child process fully isolates the worker's event loop,
# connection pool, and signal handling from pytest's, which is both safer
# and a more faithful reproduction of how this signal actually arrives.
# ----------------------------------------------------------------------
def test_sigterm_causes_graceful_shutdown_not_a_kill():
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.workers.retention_worker"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Generous margin for the process to import and reach
        # `loop.add_signal_handler` (synchronous, before the worker's
        # first `await`) — not required for correctness, just to avoid
        # signalling before it's listening.
        time.sleep(2.0)
        assert proc.poll() is None, f"worker exited early:\n{proc.stdout.read() if proc.stdout else ''}"

        proc.send_signal(signal.SIGTERM)

        try:
            returncode = proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            raise AssertionError(
                "retention_worker did not exit within 10s of SIGTERM "
                "(had to be killed) — shutdown was not graceful"
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    output = proc.stdout.read() if proc.stdout else ""
    # Exit code 0 = `run_forever()` returned normally (its `finally:` —
    # heartbeat cancel, `database.dispose()` — ran to completion without
    # raising), not the OS default terminate action (which would show up
    # as a negative/signal-killed return code).
    assert returncode == 0, f"expected graceful exit (0), got {returncode}:\n{output}"
    assert "review_retention_worker.sigterm_received" in output, output
