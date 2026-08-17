"""`NotificationDeliveryService.retry` — only a `FAILED` delivery can be
retried, and retrying resets the attempt counter for a clean backoff cycle
(plan §6a/§13)."""

import uuid

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.services.notification_delivery_service import NotificationDeliveryService
from sendlo_shared.exceptions import ConflictException, NotFoundException

pytestmark = pytest.mark.asyncio


def _service(db_session) -> NotificationDeliveryService:
    return NotificationDeliveryService(delivery_repo=NotificationDeliveryRepository(db_session))


async def test_retry_a_failed_delivery_resets_it_to_pending(db_session):
    delivery = await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="k", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.FAILED, attempts=5,
            last_error="exhausted", next_retry_at=None,
        )
    )

    retried = await _service(db_session).retry(delivery.id)

    assert retried.status == DeliveryStatus.PENDING
    assert retried.attempts == 0
    assert retried.last_error is None
    assert retried.next_retry_at is None


async def test_retry_a_non_failed_delivery_raises_conflict(db_session):
    delivery = await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="k", channel=Channel.EMAIL, recipient_user_id=uuid.uuid4(),
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.SENT,
        )
    )

    with pytest.raises(ConflictException):
        await _service(db_session).retry(delivery.id)


async def test_retry_unknown_delivery_raises_not_found(db_session):
    with pytest.raises(NotFoundException):
        await _service(db_session).retry(uuid.uuid4())
