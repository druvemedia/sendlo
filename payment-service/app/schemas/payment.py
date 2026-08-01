from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.schemas.checkout import CheckoutResponse


class PaymentResponse(BaseModel):
    id: UUID
    plan_id: UUID
    subscription_id: UUID | None
    provider_order_id: str | None
    provider_payment_id: str | None
    amount: int
    currency: str
    status: str
    method: str | None
    error_code: str | None
    error_description: str | None
    captured_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class PaymentRetryResponse(BaseModel):
    """`POST /payments/{id}/retry` — `checkout` is the exact same
    `CheckoutResponse` shape `POST /checkout/order` already returns, not a
    new one; the frontend already knows how to launch Checkout.js from it.
    `payment_id` here is the ORIGINAL failed payment (for reference), not
    the new one — that lives at `checkout.payment_id`.
    """

    payment_id: UUID
    checkout: CheckoutResponse
