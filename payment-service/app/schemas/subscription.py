from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.schemas.checkout import CheckoutResponse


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
    renewal_mode: str
    # Always null until Phase 4 wires the grace-period logic that sets it —
    # exposed now so the response shape doesn't need to change again then.
    grace_until: datetime | None
    # Phase 5: a scheduled upgrade/downgrade effective at the next billing
    # cycle — null unless one is pending.
    pending_plan_id: UUID | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PlanChangeRequest(BaseModel):
    plan_id: UUID
    effective: Literal["immediate", "next_cycle"] = "next_cycle"


class PlanChangeResponse(BaseModel):
    """`POST /subscription/change-plan` — exactly one of `subscription`/
    `checkout` is populated, matching `effective`. `next_cycle` has nothing
    to pay right now (the change is scheduled); `immediate` reuses the
    exact same `CheckoutResponse` shape as everywhere else — a fresh order
    for MANUAL, a fresh subscription-in-`PENDING` for AUTO."""

    effective: Literal["immediate", "next_cycle"]
    subscription: SubscriptionResponse | None = None
    checkout: CheckoutResponse | None = None
