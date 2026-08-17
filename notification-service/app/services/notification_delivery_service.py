"""Delivery-log reads + the one real mutation: manual retry (plan §6a).
Only a `FAILED` row can be retried — resets it to `PENDING` with a clean
attempt counter so the dispatch worker's normal sweep picks it up on its
next tick, same idea as `subscription_worker`'s reconciliation sweep
picking up anything eligible, not a bespoke immediate-dispatch path.
"""

import uuid

from app.models.enums import DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException


class NotificationDeliveryService:
    def __init__(self, *, delivery_repo: NotificationDeliveryRepository) -> None:
        self._deliveries = delivery_repo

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
        delivery.status = DeliveryStatus.PENDING
        delivery.attempts = 0
        delivery.next_retry_at = None
        delivery.last_error = None
        delivery.failed_at = None
        await self._deliveries.save(delivery)
        return delivery
