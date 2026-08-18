"""`DatabaseInAppProvider` — the "provider" that's really a direct,
idempotent DB write (plan §8, Gate 3). `delivery_id` is a real FK to
`notification_deliveries.id` — each test creates a genuine delivery row
first (see `test_in_app_notification_repository.py`'s module docstring
for why a random UUID here would hide a real FK violation behind the
idempotency check instead)."""

import uuid

import pytest

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.providers.in_app import DatabaseInAppProvider
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository

pytestmark = pytest.mark.asyncio


async def _make_delivery(db_session, *, recipient_user_id) -> NotificationDelivery:
    return await NotificationDeliveryRepository(db_session).create_if_not_duplicate(
        NotificationDelivery(
            notification_key="workflow_failed", channel=Channel.IN_APP, recipient_user_id=recipient_user_id,
            triggering_event_id=str(uuid.uuid4()), status=DeliveryStatus.PENDING,
        )
    )


def _provider(db_session) -> DatabaseInAppProvider:
    return DatabaseInAppProvider(in_app_repo=InAppNotificationRepository(db_session))


async def test_send_creates_a_row_and_reports_success(db_session):
    user_id = uuid.uuid4()
    delivery = await _make_delivery(db_session, recipient_user_id=user_id)
    result = await _provider(db_session).send(
        user_id=user_id, notification_key="workflow_failed", delivery_id=delivery.id, title="t", body="b",
        icon_url="warning", action_url="https://x",
    )
    assert result.success is True
    assert result.provider_message_id is not None


async def test_send_is_idempotent_per_delivery_id(db_session):
    provider = _provider(db_session)
    user_id = uuid.uuid4()
    delivery = await _make_delivery(db_session, recipient_user_id=user_id)

    first = await provider.send(
        user_id=user_id, notification_key="k", delivery_id=delivery.id, title="t", body="b", icon_url=None,
        action_url=None,
    )
    second = await provider.send(
        user_id=user_id, notification_key="k", delivery_id=delivery.id, title="t", body="b", icon_url=None,
        action_url=None,
    )

    assert first.success is True
    assert second.success is True  # still success — the notification already exists, not a failure to retry

    items, total = await InAppNotificationRepository(db_session).list_page_for_user(
        user_id=user_id, offset=0, limit=10
    )
    assert total == 1
