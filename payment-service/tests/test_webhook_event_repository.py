"""Integration tests for `WebhookEventRepository`, run against the real
(migrated) `payment` schema. Mirrors webhook-service's
`test_event_repository.py` — same outbox/dedup shape."""

import uuid

import pytest

from app.models.enums import ProcessingStatus
from app.repositories.webhook_event_repository import WebhookEventRepository

pytestmark = pytest.mark.asyncio


def _fp() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


async def test_create_defaults_to_pending(db_session):
    repo = WebhookEventRepository(db_session)
    event = await repo.create_if_not_duplicate(
        event_type="payment.captured", payload={"n": 1}, payload_fingerprint=_fp()
    )
    assert event.processing_status == ProcessingStatus.PENDING


async def test_duplicate_fingerprint_returns_none(db_session):
    repo = WebhookEventRepository(db_session)
    fingerprint = _fp()
    first = await repo.create_if_not_duplicate(
        event_type="payment.captured", payload={"n": 1}, payload_fingerprint=fingerprint
    )
    assert first is not None

    duplicate = await repo.create_if_not_duplicate(
        event_type="payment.captured", payload={"n": 1}, payload_fingerprint=fingerprint
    )
    assert duplicate is None


async def test_mark_published_sets_processed_at(db_session):
    repo = WebhookEventRepository(db_session)
    event = await repo.create_if_not_duplicate(event_type="payment.captured", payload={}, payload_fingerprint=_fp())

    await repo.mark_published(event)

    assert event.processing_status == ProcessingStatus.PUBLISHED
    assert event.processed_at is not None


async def test_mark_failed_records_error_and_increments_attempts(db_session):
    repo = WebhookEventRepository(db_session)
    event = await repo.create_if_not_duplicate(event_type="payment.failed", payload={}, payload_fingerprint=_fp())

    await repo.mark_failed(event, error="connection refused")

    assert event.processing_status == ProcessingStatus.FAILED
    assert event.publish_attempts == 1
    assert event.last_error == "connection refused"


async def test_list_due_only_returns_pending_and_due_events(db_session):
    repo = WebhookEventRepository(db_session)
    pending = await repo.create_if_not_duplicate(event_type="payment.captured", payload={}, payload_fingerprint=_fp())
    published = await repo.create_if_not_duplicate(event_type="payment.captured", payload={}, payload_fingerprint=_fp())
    await repo.mark_published(published)

    due_ids = {e.id for e in await repo.list_due()}

    assert pending.id in due_ids
    assert published.id not in due_ids
