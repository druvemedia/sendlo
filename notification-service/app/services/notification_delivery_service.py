"""Delivery-log reads + the one real mutation: manual retry (plan §6a).
Only a `FAILED` row can be retried — resets it to `PENDING` with a clean
attempt counter so the dispatch worker's normal sweep picks it up on its
next tick, same idea as `subscription_worker`'s reconciliation sweep
picking up anything eligible, not a bespoke immediate-dispatch path.

Phase 2 E1: while push delivery is switched off (`NOTIFICATIONS_PUSH_ENABLED`), a FAILED PUSH row
is refused with a conflict and left exactly as it is, instead of being reset to PENDING only for
the dispatcher to suppress it. Email and in-app retries are unaffected.
"""

import uuid

from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException

PUSH_RETRY_DISABLED_MESSAGE = (
    "Push delivery is disabled (NOTIFICATIONS_PUSH_ENABLED is off), so a PUSH delivery cannot be "
    "retried; it stays FAILED"
)


class NotificationDeliveryService:
    def __init__(self, *, delivery_repo: NotificationDeliveryRepository, push_enabled: bool = False) -> None:
        # Off unless the caller passes the setting, the same fail-closed default as the switch itself.
        self._deliveries = delivery_repo
        self._push_enabled = push_enabled

    async def get_delivery(self, delivery_id: uuid.UUID) -> NotificationDelivery:
        delivery = await self._deliveries.get_by_id(delivery_id)
        if delivery is None:
            raise NotFoundException("Delivery not found")
        return delivery

    async def list_deliveries(self, **kwargs) -> tuple[list[NotificationDelivery], int]:
        return await self._deliveries.list_page(**kwargs)

    async def retry(self, delivery_id: uuid.UUID) -> NotificationDelivery:
        delivery = await self.get_delivery(delivery_id)
        if delivery.status != DeliveryStatus.FAILED:
            raise ConflictException(
                f"Only FAILED deliveries can be retried (current status: {delivery.status.value})"
            )
        if delivery.channel == Channel.PUSH and not self._push_enabled:
            raise ConflictException(PUSH_RETRY_DISABLED_MESSAGE)
        delivery.status = DeliveryStatus.PENDING
        delivery.attempts = 0
        delivery.next_retry_at = None
        delivery.last_error = None
        delivery.failed_at = None
        await self._deliveries.save(delivery)
        return delivery
