"""Tests for `app/workers/review_event_publisher.py`.

`run_once` drives the module-singleton `database` engine, so each test
wraps its whole async body in one `asyncio.run` loop and disposes that
engine before the loop closes — the same isolation whatsapp-service's
API tests use for worker/DB singletons. The RabbitMQ boundary is swapped
for a capture list via monkeypatch.
"""

import asyncio
import uuid

from app.db.session import database
from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.workers import review_event_publisher as worker
from sendlo_shared.event_bus import ReviewRatingSelectedEvent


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
            assert "broker down" in (refreshed.last_error or "")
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
