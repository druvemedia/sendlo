from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class SubscriptionCancelRequest(BaseModel):
    cancel_at_period_end: bool = True


class SubscriptionResponse(BaseModel):
    id: UUID
    plan_id: UUID
    status: str
    trial_end: datetime | None
    current_period_start: datetime | None
    current_period_end: datetime | None
    cancel_at_period_end: bool
    cancelled_at: datetime | None
    short_url: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
