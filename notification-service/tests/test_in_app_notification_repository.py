"""Integration tests for `InAppNotificationRepository` — idempotent
creation, user-scoped ownership on every read/write, pagination, unread
count, mark-read/mark-all-read (Gate 3).

`delivery_id` is a real FK to `notification_deliveries.id` — every test
that needs one creates a genuine `NotificationDelivery` row first via
`_make_delivery`, rather than a random UUID (which would fail the FK
constraint, not the uniqueness one, and get misread by a broad
`except IntegrityError` as "duplicate" instead of "invalid reference").
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository

pytestmark = pytest.mark.asyncio


async def _make_delivery(db_session) -> NotificationDelivery:
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.IN_APP, recipient_user_id=uuid.uuid4(),
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )


def _notif(**overrides) -> InAppNotification:
    defaults = dict(user_id=uuid.uuid4(), notification_key="workflow_failed", title="Title", body="Body")
    defaults.update(overrides)
    return InAppNotification(**defaults)


async def test_create_if_not_duplicate_creates_a_row(db_session):
    repo = InAppNotificationRepository(db_session)
    delivery = await _make_delivery(db_session)
    notif = await repo.create_if_not_duplicate(_notif(delivery_id=delivery.id))
    assert notif is not None


async def test_create_if_not_duplicate_returns_none_on_delivery_id_conflict(db_session):
    """Simulates the crash-and-retry scenario Gate 3's audit finding
    describes: the SAME delivery_id dispatched twice must produce exactly
    one row."""
    repo = InAppNotificationRepository(db_session)
    delivery = await _make_delivery(db_session)
    first = await repo.create_if_not_duplicate(_notif(delivery_id=delivery.id))
    second = await repo.create_if_not_duplicate(_notif(delivery_id=delivery.id))
    assert first is not None
    assert second is None

    # Session still usable afterward — nested-savepoint idiom, same as
    # NotificationDeliveryRepository/UsageLedgerRepository.
    other_delivery = await _make_delivery(db_session)
    third = await repo.create_if_not_duplicate(_notif(delivery_id=other_delivery.id))
    assert third is not None


async def test_get_by_id_for_user_returns_none_for_wrong_user(db_session):
    """The exact DB-level enforcement behind "User A cannot access User
    B's notifications" — a correct id with the WRONG user_id must come
    back empty, not the row."""
    repo = InAppNotificationRepository(db_session)
    owner = uuid.uuid4()
    attacker = uuid.uuid4()
    delivery = await _make_delivery(db_session)
    notif = await repo.create_if_not_duplicate(_notif(user_id=owner, delivery_id=delivery.id))

    assert await repo.get_by_id_for_user(notification_id=notif.id, user_id=owner) is not None
    assert await repo.get_by_id_for_user(notification_id=notif.id, user_id=attacker) is None


async def test_list_page_for_user_only_returns_own_notifications(db_session):
    repo = InAppNotificationRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    await repo.create_if_not_duplicate(_notif(user_id=user_b, delivery_id=(await _make_delivery(db_session)).id))

    items, total = await repo.list_page_for_user(user_id=user_a, offset=0, limit=100)
    assert total == 2
    assert all(item.user_id == user_a for item in items)


async def test_list_page_for_user_orders_newest_first_and_paginates(db_session):
    repo = InAppNotificationRepository(db_session)
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    older = await repo.create_if_not_duplicate(
        _notif(user_id=user_id, delivery_id=(await _make_delivery(db_session)).id, created_at=now - timedelta(seconds=2))
    )
    newer = await repo.create_if_not_duplicate(
        _notif(user_id=user_id, delivery_id=(await _make_delivery(db_session)).id, created_at=now - timedelta(seconds=1))
    )

    page1, total = await repo.list_page_for_user(user_id=user_id, offset=0, limit=1)
    assert total == 2
    assert page1[0].id == newer.id

    page2, _ = await repo.list_page_for_user(user_id=user_id, offset=1, limit=1)
    assert page2[0].id == older.id


async def test_unread_count_for_user(db_session):
    repo = InAppNotificationRepository(db_session)
    user_id = uuid.uuid4()
    await repo.create_if_not_duplicate(
        _notif(user_id=user_id, delivery_id=(await _make_delivery(db_session)).id, is_read=False)
    )
    await repo.create_if_not_duplicate(
        _notif(user_id=user_id, delivery_id=(await _make_delivery(db_session)).id, is_read=False)
    )
    await repo.create_if_not_duplicate(
        _notif(user_id=user_id, delivery_id=(await _make_delivery(db_session)).id, is_read=True)
    )

    assert await repo.unread_count_for_user(user_id) == 2


async def test_mark_read_sets_flag_and_timestamp(db_session):
    repo = InAppNotificationRepository(db_session)
    delivery = await _make_delivery(db_session)
    notif = await repo.create_if_not_duplicate(_notif(delivery_id=delivery.id))
    assert notif.is_read is False
    assert notif.read_at is None

    await repo.mark_read(notif)

    assert notif.is_read is True
    assert notif.read_at is not None


async def test_mark_all_read_for_user_only_affects_that_user(db_session):
    repo = InAppNotificationRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    b_notif = await repo.create_if_not_duplicate(
        _notif(user_id=user_b, delivery_id=(await _make_delivery(db_session)).id)
    )

    marked = await repo.mark_all_read_for_user(user_a)

    assert marked == 2
    assert await repo.unread_count_for_user(user_a) == 0
    await db_session.refresh(b_notif)
    assert b_notif.is_read is False  # untouched


async def test_mark_all_read_is_a_safe_no_op_when_nothing_unread(db_session):
    repo = InAppNotificationRepository(db_session)
    user_id = uuid.uuid4()
    assert await repo.mark_all_read_for_user(user_id) == 0


async def test_delete_for_user_removes_rows_and_only_that_users(db_session):
    """Gate 9 hard-delete saga step."""
    repo = InAppNotificationRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    await repo.create_if_not_duplicate(_notif(user_id=user_a, delivery_id=(await _make_delivery(db_session)).id))
    b_notif = await repo.create_if_not_duplicate(
        _notif(user_id=user_b, delivery_id=(await _make_delivery(db_session)).id)
    )

    deleted = await repo.delete_for_user(user_a)

    assert deleted == 2
    items, total = await repo.list_page_for_user(user_id=user_a, offset=0, limit=100)
    assert total == 0
    assert items == []
    still_there, _ = await repo.list_page_for_user(user_id=user_b, offset=0, limit=100)
    assert b_notif.id in {n.id for n in still_there}


async def test_delete_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    repo = InAppNotificationRepository(db_session)
    assert await repo.delete_for_user(uuid.uuid4()) == 0
