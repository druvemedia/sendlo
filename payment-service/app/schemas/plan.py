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
    limits: dict
    features: dict
    created_at: datetime

    model_config = {"from_attributes": True}


class CurrentPlanResponse(BaseModel):
    """`GET /plans/current` — deliberately a thinner shape than `PlanResponse`:
    a Free-tier caller has no real `Plan` row at all (see the confirmed
    decision that "Free" is represented as "no non-terminal Subscription
    exists", not a fake `amount=0` Plan row), so this can't reuse the same
    schema without every other field going fake/null for that case."""

    plan: str
    limits: dict
    features: dict
