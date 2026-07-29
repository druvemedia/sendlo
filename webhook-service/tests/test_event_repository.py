"""Integration tests for `EventRepository`, run against the real (migrated) `webhook` schema."""

import uuid

import pytest

from app.models.enums import ProcessingStatus
from app.repositories.event_repository import EventRepository

pytestmark = pytest.mark.asyncio


def _fp() -> str:
    """A unique fake fingerprint per call — the real one is SHA-256 of the
    change payload (see `app/services/webhook_service.py`), but these tests
    only care about repository-level dedup behavior.
    """
    return uuid.uuid4().hex + uuid.uuid4().hex  # 64 chars, matches the column length


async def test_create_defaults_to_pending(db_session):
    repo = EventRepository(db_session)
    event = await repo.create_if_not_duplicate(
        meta_field="comments",
        payload={"raw": "payload"},
        payload_fingerprint=_fp(),
        comment_id="comment-1",
        instagram_user_id="page-1",
        comment_text="link",
    )

    assert event.processing_status == ProcessingStatus.PENDING
    assert event.processed is False


async def test_duplicate_comment_id_returns_none(db_session):
    """Meta retries webhook deliveries; the same comment_id must not be stored twice."""
    repo = EventRepository(db_session)
    first = await repo.create_if_not_duplicate(
        meta_field="comments", payload={"n": 1}, payload_fingerprint=_fp(), comment_id="dup-1"
    )
    assert first is not None

    duplicate = await repo.create_if_not_duplicate(
        meta_field="comments", payload={"n": 2}, payload_fingerprint=_fp(), comment_id="dup-1"
    )
    assert duplicate is None


async def test_duplicate_fingerprint_returns_none(db_session):
    """A byte-identical retried delivery is caught even without a comment_id."""
    repo = EventRepository(db_session)
    fingerprint = _fp()
    first = await repo.create_if_not_duplicate(
        meta_field="mentions", payload={"n": 1}, payload_fingerprint=fingerprint
    )
    assert first is not None

    duplicate = await repo.create_if_not_duplicate(
        meta_field="mentions", payload={"n": 1}, payload_fingerprint=fingerprint
    )
    assert duplicate is None


async def test_null_comment_id_is_not_constrained(db_session):
    """Non-comment event types (no comment_id) shouldn't collide with each other."""
    repo = EventRepository(db_session)
    first = await repo.create_if_not_duplicate(
        meta_field="mentions", payload={"n": 1}, payload_fingerprint=_fp()
    )
    second = await repo.create_if_not_duplicate(
        meta_field="mentions", payload={"n": 2}, payload_fingerprint=_fp()
    )
    assert first is not None
    assert second is not None


async def test_mark_published_updates_status_and_processed_flag(db_session):
    repo = EventRepository(db_session)
    event = await repo.create_if_not_duplicate(
        meta_field="comments", payload={}, payload_fingerprint=_fp(), comment_id="comment-2"
    )

    await repo.mark_published(event)

    assert event.processing_status == ProcessingStatus.PUBLISHED
    assert event.processed is True
    assert event.processed_at is not None


async def test_mark_failed_records_error_and_increments_attempts(db_session):
    repo = EventRepository(db_session)
    event = await repo.create_if_not_duplicate(
        meta_field="comments", payload={}, payload_fingerprint=_fp(), comment_id="comment-3"
    )

    await repo.mark_failed(event, error="connection refused")

    assert event.processing_status == ProcessingStatus.FAILED
    assert event.publish_attempts == 1
    assert event.last_error == "connection refused"


async def test_list_pending_only_returns_pending_events(db_session):
    repo = EventRepository(db_session)
    pending = await repo.create_if_not_duplicate(
        meta_field="comments", payload={}, payload_fingerprint=_fp(), comment_id="pending-1"
    )
    published = await repo.create_if_not_duplicate(
        meta_field="comments", payload={}, payload_fingerprint=_fp(), comment_id="published-1"
    )
    await repo.mark_published(published)

    pending_events = await repo.list_pending()
    pending_ids = {e.id for e in pending_events}

    assert pending.id in pending_ids
    assert published.id not in pending_ids
