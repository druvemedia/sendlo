"""Tests for `app/workers/review_event_publisher.py`.

`run_once` drives the module-singleton `database` engine, so each test
wraps its whole async body in one `asyncio.run` loop and disposes that
engine before the loop closes — the same isolation whatsapp-service's
API tests use for worker/DB singletons. The RabbitMQ boundary is swapped
for a capture list via monkeypatch.
"""

import asyncio
import signal
import subprocess
import sys
import time
import uuid
from datetime import timedelta

from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.workers import review_event_publisher as worker
from sendlo_shared.event_bus import (
    ReviewCollectedEvent,
    ReviewPrivateFeedbackSubmittedEvent,
    ReviewRatingSelectedEvent,
)
from sendlo_shared.utils import utcnow


def _rating_event() -> ReviewRatingSelectedEvent:
    return ReviewRatingSelectedEvent(
        business_id=str(uuid.uuid4()),
        location_id=str(uuid.uuid4()),
        campaign_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        rating=5,
        route="GOOGLE",
    )


async def _wipe() -> None:
    async with database.session_scope() as session:
        await session.execute(ReviewOutbox.__table__.delete())


def test_run_once_publishes_pending_row_and_marks_published(monkeypatch):
    published: list = []

    async def fake_publish(event):
        published.append(event)

    monkeypatch.setattr(worker.event_publisher, "publish", fake_publish)

    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            row = await ReviewOutboxRepository(session).enqueue(_rating_event())
            row_id = row.id

        attempted = await worker.run_once()

        async with database.session_scope() as session:
            refreshed = await session.get(ReviewOutbox, row_id)
            assert refreshed.processing_status == OutboxStatus.PUBLISHED
            assert refreshed.processed_at is not None
        await _wipe()
        await database.dispose()
        return attempted

    attempted = asyncio.run(impl())
    assert attempted == 1
    assert [e.event_name for e in published] == ["review.rating_selected"]


def test_publish_failure_schedules_a_retry_without_losing_the_row(monkeypatch):
    async def boom(event):
        raise RuntimeError("broker down")

    monkeypatch.setattr(worker.event_publisher, "publish", boom)

    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            row = await ReviewOutboxRepository(session).enqueue(_rating_event())
            row_id = row.id

        await worker.run_once()

        async with database.session_scope() as session:
            refreshed = await session.get(ReviewOutbox, row_id)
            assert refreshed.processing_status == OutboxStatus.PENDING
            assert refreshed.publish_attempts == 1
            assert refreshed.next_retry_at is not None
            assert (refreshed.last_error or "").startswith("RuntimeError at ")
        await _wipe()
        await database.dispose()

    asyncio.run(impl())


def test_unknown_event_name_is_marked_failed_not_retried_forever(monkeypatch):
    async def noop(event):
        return None

    monkeypatch.setattr(worker.event_publisher, "publish", noop)

    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            row = ReviewOutbox(event_name="review.not_a_real_event", payload={"event_name": "x"})
            session.add(row)
            await session.flush()
            row_id = row.id

        await worker.run_once()

        async with database.session_scope() as session:
            refreshed = await session.get(ReviewOutbox, row_id)
            assert refreshed.processing_status == OutboxStatus.FAILED
            assert "unknown event_name" in (refreshed.last_error or "")
        await _wipe()
        await database.dispose()

    asyncio.run(impl())


# ----------------------------------------------------------------------
# Phase 1B: the owner survives the outbox retry path
# ----------------------------------------------------------------------
def _owner_events(owner: str):
    common = dict(
        user_id=owner,
        business_id=str(uuid.uuid4()),
        location_id=str(uuid.uuid4()),
        campaign_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
    )
    return [
        ReviewPrivateFeedbackSubmittedEvent(
            **common, rating=2, private_feedback_id=str(uuid.uuid4()), text_length=12
        ),
        ReviewCollectedEvent(
            **common,
            rating=5,
            review_collection_id=str(uuid.uuid4()),
            service_ids=[str(uuid.uuid4())],
            question_set_version_ids=[str(uuid.uuid4())],
            question_count=3,
            answered_count=3,
            words_length=40,
        ),
    ]


def test_owner_events_keep_event_id_and_owner_across_a_failed_publish(monkeypatch):
    """First attempt fails (broker down) -> row stays PENDING; the retry
    republishes the SAME event — same `event_id` (the consumer's dedup
    anchor) and same owner `user_id`."""
    owner = str(uuid.uuid4())
    events = _owner_events(owner)
    published: list = []
    fail = {"on": True}

    async def flaky(event):
        if fail["on"]:
            raise RuntimeError("broker down")
        published.append(event)

    monkeypatch.setattr(worker.event_publisher, "publish", flaky)

    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            repo = ReviewOutboxRepository(session)
            row_ids = [(await repo.enqueue(e)).id for e in events]

        await worker.run_once()
        async with database.session_scope() as session:
            for row_id in row_ids:
                row = await session.get(ReviewOutbox, row_id)
                assert row.processing_status == OutboxStatus.PENDING
                assert row.publish_attempts == 1
            # make the retry due now instead of waiting out the backoff
            await session.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id.in_(row_ids))
                .values(next_retry_at=utcnow() - timedelta(seconds=1))
            )

        fail["on"] = False
        await worker.run_once()
        async with database.session_scope() as session:
            for row_id in row_ids:
                row = await session.get(ReviewOutbox, row_id)
                assert row.processing_status == OutboxStatus.PUBLISHED
        await _wipe()
        await database.dispose()

    asyncio.run(impl())
    assert sorted(e.event_name for e in published) == sorted(e.event_name for e in events)
    by_name = {e.event_name: e for e in published}
    for original in events:
        sent = by_name[original.event_name]
        assert sent.event_id == original.event_id
        assert sent.user_id == owner
        assert sent.event_version == 2


def test_version_1_owner_event_rows_still_publish(monkeypatch):
    """A row enqueued before this change (v1, no `user_id`) is still
    published, not stranded as FAILED; it simply names no owner, which
    notification-service skips."""
    published: list = []

    async def capture(event):
        published.append(event)

    monkeypatch.setattr(worker.event_publisher, "publish", capture)

    async def impl():
        await _wipe()
        row_ids = []
        async with database.session_scope() as session:
            for e in _owner_events(str(uuid.uuid4())):
                payload = e.model_dump(mode="json")
                del payload["user_id"]
                payload["event_version"] = 1
                row = ReviewOutbox(event_name=e.event_name, payload=payload)
                session.add(row)
                await session.flush()
                row_ids.append(row.id)
        await worker.run_once()
        async with database.session_scope() as session:
            for row_id in row_ids:
                row = await session.get(ReviewOutbox, row_id)
                assert row.processing_status == OutboxStatus.PUBLISHED
        await _wipe()
        await database.dispose()

    asyncio.run(impl())
    assert len(published) == 2
    assert all(e.user_id is None and e.event_version == 1 for e in published)


# ----------------------------------------------------------------------
# RC-9: outbox visibility repository methods
# ----------------------------------------------------------------------
def test_count_failed_and_oldest_pending_age():
    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            repo = ReviewOutboxRepository(session)
            pending_new = await repo.enqueue(_rating_event())
            pending_old = await repo.enqueue(_rating_event())
            failed_one = await repo.enqueue(_rating_event())
            failed_two = await repo.enqueue(_rating_event())
            published = await repo.enqueue(_rating_event())

            old_created_at = utcnow() - timedelta(hours=3)
            await session.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id == pending_old.id)
                .values(created_at=old_created_at)
            )
            await session.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id.in_([failed_one.id, failed_two.id]))
                .values(processing_status=OutboxStatus.FAILED)
            )
            await session.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id == published.id)
                .values(processing_status=OutboxStatus.PUBLISHED)
            )

        async with database.session_scope() as session:
            repo = ReviewOutboxRepository(session)
            failed_count = await repo.count_failed()
            age = await repo.oldest_pending_age_seconds(now=utcnow())

        await _wipe()
        await database.dispose()
        return failed_count, age

    failed_count, age = asyncio.run(impl())
    assert failed_count == 2
    # the oldest PENDING row (backdated ~3h) drives the age, not the fresh one
    assert 3 * 3600 - 30 < age < 3 * 3600 + 30


def test_oldest_pending_age_is_none_with_no_pending_rows():
    async def impl():
        await _wipe()
        async with database.session_scope() as session:
            repo = ReviewOutboxRepository(session)
            row = await repo.enqueue(_rating_event())
            await session.execute(
                update(ReviewOutbox)
                .where(ReviewOutbox.id == row.id)
                .values(processing_status=OutboxStatus.PUBLISHED)
            )
        async with database.session_scope() as session:
            age = await ReviewOutboxRepository(session).oldest_pending_age_seconds(now=utcnow())
        await _wipe()
        await database.dispose()
        return age

    assert asyncio.run(impl()) is None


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
        [sys.executable, "-m", "app.workers.review_event_publisher"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        # Generous margin for the process to import, connect to RabbitMQ,
        # and reach `loop.add_signal_handler` (synchronous, before the
        # worker's first `await` other than connecting) — not required for
        # correctness, just to avoid signalling before it's listening.
        time.sleep(2.0)
        assert proc.poll() is None, f"worker exited early:\n{proc.stdout.read() if proc.stdout else ''}"

        proc.send_signal(signal.SIGTERM)

        try:
            returncode = proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            raise AssertionError(
                "review_event_publisher did not exit within 10s of SIGTERM "
                "(had to be killed) — shutdown was not graceful"
            )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    output = proc.stdout.read() if proc.stdout else ""
    # Exit code 0 = `run_forever()` returned normally (its `finally:` —
    # heartbeat cancel, RabbitMQ/Redis close, `database.dispose()` — ran to
    # completion without raising), not the OS default terminate action
    # (which would show up as a negative/signal-killed return code).
    assert returncode == 0, f"expected graceful exit (0), got {returncode}:\n{output}"
    assert "review_event_publisher.sigterm_received" in output, output
