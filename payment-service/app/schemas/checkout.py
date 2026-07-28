from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.plan import PlanResponse


class CheckoutRequest(BaseModel):
    """`extra="forbid"` so a client can't smuggle an `amount` field in even
    accidentally — the amount is always derived server-side from the
    referenced `plans` row (see plan deviation #5)."""

    model_config = ConfigDict(extra="forbid")

    plan_id: UUID


class CheckoutResponse(BaseModel):
    """Returned by `CheckoutService.create_checkout` and, verbatim, by
    `POST /api/v1/checkout` — also what gets JSON-cached in Redis for
    idempotent-replay of a duplicate checkout request."""

    checkout_type: Literal["order", "subscription"]
    razorpay_key_id: str
    plan: PlanResponse
    order_id: str | None = None
    amount: int | None = None
    currency: str | None = None
    subscription_id: UUID | None = None
    provider_subscription_id: str | None = None
    short_url: str | None = None
    status: str | None = None
