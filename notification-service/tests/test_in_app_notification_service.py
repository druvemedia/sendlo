"""`InAppNotificationService` — the creator-facing ownership boundary
(plan §6b, Gate 3): "User A cannot access User B's notifications" is
proven here at the service layer, on top of the repository-level proof in
`test_in_app_notification_repository.py`. `delivery_id` is a real FK — see
that file's module docstring for why each test creates a genuine delivery
row rather than a random UUID."""

import uuid

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.services.in_app_notification_service import InAppNotificationService
from sendlo_shared.exceptions import NotFoundException

pytestmark = pytest.mark.asyncio


async def _make_delivery(db_session, *, recipient_user_id) -> NotificationDelivery:
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.IN_APP, recipient_user_id=recipient_user_id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )


def _service(db_session) -> InAppNotificationService:
    return InAppNotificationService(in_app_repo=InAppNotificationRepository(db_session))


async def _create_notification(db_session, *, user_id):
    delivery = await _make_delivery(db_session, recipient_user_id=user_id)
    notif = InAppNotification(
        user_id=user_id, notification_key="workflow_failed", delivery_id=delivery.id, title="t", body="b",
    )
    return await InAppNotificationRepository(db_session).create_if_not_duplicate(notif)


async def test_get_notification_returns_own_notification(db_session):
    user_id = uuid.uuid4()
    notif = await _create_notification(db_session, user_id=user_id)
    service = _service(db_session)

    fetched = await service.get_notification(user_id=user_id, notification_id=notif.id)
    assert fetched.id == notif.id


async def test_get_notification_raises_not_found_for_another_users_notification(db_session):
    owner = uuid.uuid4()
    attacker = uuid.uuid4()
    notif = await _create_notification(db_session, user_id=owner)
    service = _service(db_session)

    with pytest.raises(NotFoundException):
        await service.get_notification(user_id=attacker, notification_id=notif.id)


async def test_get_notification_raises_not_found_for_unknown_id(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.get_notification(user_id=uuid.uuid4(), notification_id=uuid.uuid4())


async def test_mark_read_rejects_another_users_notification(db_session):
    owner = uuid.uuid4()
    attacker = uuid.uuid4()
    notif = await _create_notification(db_session, user_id=owner)
    service = _service(db_session)

    with pytest.raises(NotFoundException):
        await service.mark_read(user_id=attacker, notification_id=notif.id)

    # Untouched — the attacker's failed attempt didn't mark it read.
    fetched = await service.get_notification(user_id=owner, notification_id=notif.id)
    assert fetched.is_read is False


async def test_mark_read_is_idempotent(db_session):
    user_id = uuid.uuid4()
    notif = await _create_notification(db_session, user_id=user_id)
    service = _service(db_session)

    first = await service.mark_read(user_id=user_id, notification_id=notif.id)
    second = await service.mark_read(user_id=user_id, notification_id=notif.id)

    assert first.is_read is True
    assert second.is_read is True
    assert first.read_at == second.read_at  # second call didn't re-stamp it


async def test_mark_all_read_only_affects_calling_user(db_session):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await _create_notification(db_session, user_id=user_a)
    await _create_notification(db_session, user_id=user_a)
    await _create_notification(db_session, user_id=user_b)
    service = _service(db_session)

    marked = await service.mark_all_read(user_a)

    assert marked == 2
    assert await service.unread_count(user_a) == 0
    assert await service.unread_count(user_b) == 1


async def test_list_notifications_scoped_to_user(db_session):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await _create_notification(db_session, user_id=user_a)
    await _create_notification(db_session, user_id=user_b)
    service = _service(db_session)

    items, total = await service.list_notifications(user_id=user_a, offset=0, limit=10)
    assert total == 1
    assert items[0].user_id == user_a
