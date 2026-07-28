from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class PlanResponse(BaseModel):
    id: UUID
    slug: str
    name: str
    description: str | None
    amount: int
    currency: str
    billing_interval: str
    trial_days: int
    created_at: datetime

    model_config = {"from_attributes": True}
