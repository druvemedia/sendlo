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


async def test_count_by_status_includes_every_enum_value_and_reflects_created_rows(db_session):
    """Gate 8 dashboard — table-wide, delta-asserted, same shared-dev-DB
    reasoning as `SubscriptionRepository.count_by_status`'s own test."""
    repo = NotificationDeliveryRepository(db_session)

    before = await repo.count_by_status()
    assert set(before.keys()) == {s.value for s in DeliveryStatus}

    await repo.create_if_not_duplicate(_delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT))
    await repo.create_if_not_duplicate(_delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT))
    await repo.create_if_not_duplicate(_delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.FAILED))

    after = await repo.count_by_status()
    assert after["SENT"] - before["SENT"] == 2
    assert after["FAILED"] - before["FAILED"] == 1


async def test_count_by_channel_and_status_groups_correctly(db_session):
    repo = NotificationDeliveryRepository(db_session)
    marker_key = f"gate8-channel-stats-{uuid.uuid4().hex[:8]}"
    await repo.create_if_not_duplicate(
        _delivery(
            notification_key=marker_key, channel=Channel.EMAIL, status=DeliveryStatus.SENT,
            triggering_event_id=str(uuid.uuid4()),
        )
    )
    await repo.create_if_not_duplicate(
        _delivery(
            notification_key=marker_key, channel=Channel.EMAIL, status=DeliveryStatus.FAILED,
            triggering_event_id=str(uuid.uuid4()),
        )
    )
    await repo.create_if_not_duplicate(
        _delivery(
            notification_key=marker_key, channel=Channel.PUSH, status=DeliveryStatus.SENT,
            triggering_event_id=str(uuid.uuid4()),
        )
    )

    rows = await repo.count_by_channel_and_status()
    by_key = {(channel, status): count for channel, status, count in rows}

    assert by_key[("EMAIL", "SENT")] >= 1
    assert by_key[("EMAIL", "FAILED")] >= 1
    assert by_key[("PUSH", "SENT")] >= 1


async def test_get_backlog_stats_counts_pending_and_failed_and_tracks_oldest_pending(db_session):
    repo = NotificationDeliveryRepository(db_session)

    before = await repo.get_backlog_stats()
    await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING)
    )
    await repo.create_if_not_duplicate(
        _delivery(triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.FAILED)
    )
    after = await repo.get_backlog_stats()

    assert after["pending_count"] - before["pending_count"] == 1
    assert after["failed_count"] - before["failed_count"] == 1
    assert after["oldest_pending_created_at"] is not None


async def test_delete_for_user_removes_rows_and_only_that_recipients(db_session):
    """Gate 9 hard-delete saga step."""
    repo = NotificationDeliveryRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    a1 = await repo.create_if_not_duplicate(_delivery(recipient_user_id=user_a, triggering_event_id=str(uuid.uuid4())))
    a2 = await repo.create_if_not_duplicate(_delivery(recipient_user_id=user_a, triggering_event_id=str(uuid.uuid4())))
    b1 = await repo.create_if_not_duplicate(_delivery(recipient_user_id=user_b, triggering_event_id=str(uuid.uuid4())))

    deleted = await repo.delete_for_user(user_a)

    assert deleted == 2
    assert await repo.get_by_id(a1.id) is None
    assert await repo.get_by_id(a2.id) is None
    assert await repo.get_by_id(b1.id) is not None  # untouched


async def test_delete_for_user_never_touches_admin_test_send_rows(db_session):
    """`recipient_admin_user_id` (test-send marker) is a different id space
    from `recipient_user_id` (real creator recipient) — a creator-user
    purge must never delete an admin's own test-send delivery rows, even
    if the ids happened to collide (they never will in practice, but the
    filter must be scoped correctly regardless)."""
    repo = NotificationDeliveryRepository(db_session)
    admin_id = uuid.uuid4()
    admin_test_send = await repo.create_if_not_duplicate(
        _delivery(recipient_user_id=None, recipient_admin_user_id=admin_id, triggering_event_id=str(uuid.uuid4()))
    )

    await repo.delete_for_user(admin_id)

    assert await repo.get_by_id(admin_test_send.id) is not None


async def test_delete_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    repo = NotificationDeliveryRepository(db_session)
    assert await repo.delete_for_user(uuid.uuid4()) == 0
