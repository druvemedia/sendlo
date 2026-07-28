"""`/payments` routes — read-only history. Only the webhook path (via
`payment_outbox_worker`) ever writes to `payments`."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_payment_service
from app.schemas.payment import PaymentResponse
from app.services.payment_service import PaymentService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def list_payments(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PaymentService = Depends(get_payment_service),
) -> dict:
    payments = await service.list_payments(user_id=user_id)
    return success_response(data=[PaymentResponse.model_validate(p).model_dump(mode="json") for p in payments])


@router.get("/{payment_id}")
async def get_payment(
    payment_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PaymentService = Depends(get_payment_service),
) -> dict:
    payment = await service.get_payment(user_id=user_id, payment_id=payment_id)
    return success_response(data=PaymentResponse.model_validate(payment).model_dump(mode="json"))
