"""`/api/v1/internal/deliveries` — admin-scoped delivery log + retry
(plan §6a). Consumed exclusively by admin-service."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_notification_delivery_service
from app.models.enums import Channel, DeliveryStatus
from app.schemas.notification_delivery import NotificationDeliveryResponse
from app.services.notification_delivery_service import NotificationDeliveryService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/deliveries")
async def list_deliveries(
    page: int = 1,
    page_size: int = 25,
    status: str | None = None,
    channel: str | None = None,
    notification_key: str | None = None,
    recipient_user_id: uuid.UUID | None = None,
    campaign_id: uuid.UUID | None = None,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationDeliveryService = Depends(get_notification_delivery_service),
) -> dict:
    status_filter = None
    if status:
        try:
            status_filter = DeliveryStatus(status)
        except ValueError as exc:
            raise ValidationException(f"Invalid status {status!r}") from exc
    channel_filter = None
    if channel:
        try:
            channel_filter = Channel(channel)
        except ValueError as exc:
            raise ValidationException(f"Invalid channel {channel!r}") from exc

    items, total = await service.list_deliveries(
        offset=(page - 1) * page_size, limit=page_size, status=status_filter, channel=channel_filter,
        notification_key=notification_key, recipient_user_id=recipient_user_id, campaign_id=campaign_id,
    )
    data = [NotificationDeliveryResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/deliveries/{delivery_id}")
async def get_delivery(
    delivery_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationDeliveryService = Depends(get_notification_delivery_service),
) -> dict:
    delivery = await service.get_delivery(delivery_id)
    return success_response(data=NotificationDeliveryResponse.model_validate(delivery).model_dump(mode="json"))


@router.post("/deliveries/{delivery_id}/retry")
async def retry_delivery(
    delivery_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: NotificationDeliveryService = Depends(get_notification_delivery_service),
) -> dict:
    delivery = await service.retry(delivery_id)
    return success_response(
        data=NotificationDeliveryResponse.model_validate(delivery).model_dump(mode="json"), message="Delivery re-queued"
    )
