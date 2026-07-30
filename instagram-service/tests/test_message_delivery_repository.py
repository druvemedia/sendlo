"""Tests for `MessageDeliveryRepository` against the real, migrated
`instagram.message_deliveries` table (via the rollback-isolated `db_session`
fixture) — dedup by `event_id`, the polling query, and status transitions.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import DeliveryStatus
from app.repositories.message_delivery_repository import MessageDeliveryRepository


def _kwargs(**overrides) -> dict:
    defaults = dict(
        event_id=f"evt-{uuid.uuid4().hex[:12]}",
        automation_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        instagram_account_id=uuid.uuid4(),
        recipient_id="fan-1",
        comment_id=f"comment-{uuid.uuid4().hex[:8]}",
        matched_keyword="guide",
        message="Here's your guide!",
        comment_created_at=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    return defaults


@pytest.mark.asyncio
async def test_create_if_not_duplicate_creates_pending_row(db_session):
    repo = MessageDeliveryRepository(db_session)

    delivery = await repo.create_if_not_duplicate(**_kwargs())

    assert delivery is not None
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.attempts == 0


@pytest.mark.asyncio
async def test_create_if_not_duplicate_returns_none_for_repeat_event_id(db_session):
    repo = MessageDeliveryRepository(db_session)
    kwargs = _kwargs()

    first = await repo.create_if_not_duplicate(**kwargs)
    second = await repo.create_if_not_duplicate(**kwargs)

    assert first is not None
    assert second is None


@pytest.mark.asyncio
async def test_duplicate_does_not_break_subsequent_use_of_the_session(db_session):
    """The SAVEPOINT rollback on a duplicate must not poison the outer
    transaction — same reasoning `EventRepository`'s tests already proved.
    """
    repo = MessageDeliveryRepository(db_session)
    kwargs = _kwargs()

    await repo.create_if_not_duplicate(**kwargs)
    await repo.create_if_not_duplicate(**kwargs)  # duplicate, returns None

    other = await repo.create_if_not_duplicate(**_kwargs())
    assert other is not None


@pytest.mark.asyncio
async def test_get_by_event_id_returns_the_row(db_session):
    repo = MessageDeliveryRepository(db_session)
    kwargs = _kwargs()
    created = await repo.create_if_not_duplicate(**kwargs)

    found = await repo.get_by_event_id(kwargs["event_id"])

    assert found is not None
    assert found.id == created.id


@pytest.mark.asyncio
async def test_get_by_event_id_returns_none_when_missing(db_session):
    repo = MessageDeliveryRepository(db_session)

    assert await repo.get_by_event_id("no-such-event") is None


@pytest.mark.asyncio
async def test_list_due_returns_pending_rows_with_no_next_retry_at(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())

    due = await repo.list_due(limit=100)

    assert any(d.id == created.id for d in due)


@pytest.mark.asyncio
async def test_list_due_excludes_rows_with_future_retry(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())
    await repo.schedule_retry(
        created, error="rate limited", next_retry_at=datetime.now(timezone.utc) + timedelta(hours=1)
    )

    due = await repo.list_due(limit=100)

    assert all(d.id != created.id for d in due)


@pytest.mark.asyncio
async def test_list_due_includes_rows_whose_retry_has_elapsed(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())
    await repo.schedule_retry(
        created, error="rate limited", next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    due = await repo.list_due(limit=100)

    assert any(d.id == created.id for d in due)


@pytest.mark.asyncio
async def test_list_due_excludes_sent_and_failed_rows(db_session):
    repo = MessageDeliveryRepository(db_session)
    sent = await repo.create_if_not_duplicate(**_kwargs())
    failed = await repo.create_if_not_duplicate(**_kwargs())
    await repo.mark_sent(sent, meta_message_id="mid.1")
    await repo.mark_failed(failed, error="ineligible")

    due = await repo.list_due(limit=100)
    due_ids = {d.id for d in due}

    assert sent.id not in due_ids
    assert failed.id not in due_ids


@pytest.mark.asyncio
async def test_mark_sent_sets_status_and_meta_message_id(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())

    await repo.mark_sent(created, meta_message_id="mid.abc")

    assert created.status == DeliveryStatus.SENT
    assert created.meta_message_id == "mid.abc"
    assert created.sent_at is not None


@pytest.mark.asyncio
async def test_mark_failed_sets_status_and_increments_attempts(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())

    await repo.mark_failed(created, error="outside messaging window")

    assert created.status == DeliveryStatus.FAILED
    assert created.attempts == 1
    assert created.last_error == "outside messaging window"


@pytest.mark.asyncio
async def test_schedule_retry_leaves_status_pending(db_session):
    repo = MessageDeliveryRepository(db_session)
    created = await repo.create_if_not_duplicate(**_kwargs())
    retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)

    await repo.schedule_retry(created, error="rate limited", next_retry_at=retry_at)

    assert created.status == DeliveryStatus.PENDING
    assert created.attempts == 1
    assert created.next_retry_at is not None
