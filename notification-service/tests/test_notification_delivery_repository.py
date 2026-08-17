"""Integration tests for `NotificationDeliveryRepository` — the
idempotent-insert idiom and the dispatch worker's sweep query (plan §13)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository

pytestmark = pytest.mark.asyncio


def _delivery(**overrides) -> NotificationDelivery:
    defaults = dict(
        notification_key="workflow_failed", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
        status=DeliveryStatus.PENDING,
    )
    defaults.update(overrides)
    return NotificationDelivery(**defaults)


async def test_create_if_not_duplicate_creates_a_row(db_session):
    repo = NotificationDeliveryRepository(db_session)
    delivery = await repo.create_if_not_duplicate(_delivery(triggering_event_id="evt-1"))
    assert delivery is not None
    assert delivery.status == DeliveryStatus.PENDING


async def test_create_if_not_duplicate_event_dedup_returns_none_on_conflict(db_session):
    repo = NotificationDeliveryRepository(db_session)
    recipient = uuid.uuid4()
    first = await repo.create_if_not_duplicate(
        _delivery(recipient_user_id=recipient, triggering_event_id="evt-dup")
    )
    second = await repo.create_if_not_duplicate(
        _delivery(recipient_user_id=recipient, triggering_event_id="evt-dup")
    )
    assert first is not None
    assert second is None  # duplicate, not double-created


async def test_create_if_not_duplicate_does_not_roll_back_the_outer_transaction(db_session):
    """The nested-savepoint idiom means a duplicate insert failure doesn't
    poison the caller's own transaction — a subsequent operation in the
    same session still works, same property `UsageLedgerRepository.record_
    if_not_duplicate` already guarantees."""
    repo = NotificationDeliveryRepository(db_session)
    recipient = uuid.uuid4()
    await repo.create_if_not_duplicate(_delivery(recipient_user_id=recipient, triggering_event_id="evt-poison"))
    duplicate_result = await repo.create_if_not_duplicate(
        _delivery(recipient_user_id=recipient, triggering_event_id="evt-poison")
    )
    assert duplicate_result is None

    # Still usable — a genuinely new row in the same session/transaction.
    third = await repo.create_if_not_duplicate(_delivery(recipient_user_id=recipient, triggering_event_id="evt-fresh"))
    assert third is not None


async def test_list_dispatchable_returns_pending_with_no_retry_delay(db_session):
    repo = NotificationDeliveryRepository(db_session)
    ready = await repo.create_if_not_duplicate(_delivery(triggering_event_id=str(uuid.uuid4())))

    dispatchable = await repo.list_dispatchable(channel=Channel.EMAIL, limit=100)
    assert ready.id in {d.id for d in dispatchable}


async def test_list_dispatchable_excludes_future_retry(db_session):
    repo = NotificationDeliveryRepository(db_session)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    not_ready = await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), next_retry_at=future)
    )

    dispatchable = await repo.list_dispatchable(channel=Channel.EMAIL, limit=100)
    assert not_ready.id not in {d.id for d in dispatchable}


async def test_list_dispatchable_includes_elapsed_retry(db_session):
    repo = NotificationDeliveryRepository(db_session)
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    ready_again = await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), next_retry_at=past)
    )

    dispatchable = await repo.list_dispatchable(channel=Channel.EMAIL, limit=100)
    assert ready_again.id in {d.id for d in dispatchable}


async def test_list_dispatchable_excludes_terminal_statuses(db_session):
    repo = NotificationDeliveryRepository(db_session)
    sent = await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT)
    )
    failed = await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.FAILED)
    )
    suppressed = await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SUPPRESSED)
    )

    dispatchable_ids = {d.id for d in await repo.list_dispatchable(channel=Channel.EMAIL, limit=1000)}
    assert sent.id not in dispatchable_ids
    assert failed.id not in dispatchable_ids
    assert suppressed.id not in dispatchable_ids


async def test_list_dispatchable_excludes_other_channels(db_session):
    repo = NotificationDeliveryRepository(db_session)
    push_delivery = await repo.create_if_not_duplicate(
        _delivery(channel=Channel.PUSH, triggering_event_id=str(uuid.uuid4()))
    )

    dispatchable_ids = {d.id for d in await repo.list_dispatchable(channel=Channel.EMAIL, limit=1000)}
    assert push_delivery.id not in dispatchable_ids
