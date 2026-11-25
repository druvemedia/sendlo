"""`/payments` routes — read-only history, plus (Payment Service 2.0)
retrying a failed one-time/manual-renewal payment. The webhook path (via
`payment_outbox_worker`) is still the only thing that ever changes an
existing payment's `status`; `/retry` only ever creates a new row."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_checkout_service, get_current_user_id, get_payment_service, get_unrestricted_user_id
from app.schemas.payment import PaymentResponse
from app.services.checkout_service import CheckoutService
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


@router.post("/{payment_id}/retry", status_code=201)
async def retry_payment(
    payment_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: may create a Razorpay order/mandate/payment
    service: CheckoutService = Depends(get_checkout_service),
) -> dict:
    """Only a `FAILED` one-time or MANUAL-renewal payment can be retried —
    see `CheckoutService.create_retry_order`. An AUTO subscription's failed
    renewal charge has no self-service retry here (Razorpay's own dunning
    schedule owns that)."""
    result = await service.create_retry_order(user_id=user_id, payment_id=payment_id)
    return success_response(message="Retry order created", data=result.model_dump(mode="json"))
