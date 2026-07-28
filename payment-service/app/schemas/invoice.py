from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class InvoiceResponse(BaseModel):
    id: UUID
    subscription_id: UUID | None
    payment_id: UUID | None
    provider_invoice_id: str
    provider_invoice_number: str | None
    amount: int
    currency: str
    status: str
    invoice_url: str | None
    issued_at: datetime | None
    paid_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}
