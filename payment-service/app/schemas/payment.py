from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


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
