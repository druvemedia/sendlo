from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from app.schemas.plan import PlanResponse


class CheckoutRequest(BaseModel):
    """`extra="forbid"` so a client can't smuggle an `amount` field in even
    accidentally — the amount is always derived server-side from the
    referenced `plans` row (see plan deviation #5)."""

    model_config = ConfigDict(extra="forbid")

    plan_id: UUID
    # Chosen at checkout time, independent of the plan's own billing_interval
    # — MANUAL only applies to MONTHLY/YEARLY plans (a real Razorpay
    # Subscription vs. a manually-renewed one-time order for the same
    # entitlement period); ignored entirely for ONE_TIME plans.
    renewal_mode: Literal["AUTO", "MANUAL"] = "AUTO"


class CheckoutResponse(BaseModel):
    """Returned by `CheckoutService.create_checkout` and, verbatim, by
    `POST /api/v1/checkout` — also what gets JSON-cached in Redis for
    idempotent-replay of a duplicate checkout request."""

    checkout_type: Literal["order", "subscription"]
    razorpay_key_id: str
    plan: PlanResponse
    order_id: str | None = None
    # The local Payment.id — added in Payment Service 2.0 so the frontend has
    # something to poll GET /checkout/session/{id} with on the one-time path
    # (the subscription path already had subscription_id for this).
    payment_id: UUID | None = None
    amount: int | None = None
    currency: str | None = None
    subscription_id: UUID | None = None
    provider_subscription_id: str | None = None
    short_url: str | None = None
    status: str | None = None


class CheckoutVerifyRequest(BaseModel):
    """The payload Razorpay Checkout.js's own client-side `handler` callback
    hands the frontend on success. Exactly one of `razorpay_order_id` /
    `razorpay_subscription_id` is present, matching which checkout mode the
    widget was opened in — Razorpay uses a different signature construction
    for each (see `CheckoutVerifyService`)."""

    model_config = ConfigDict(extra="forbid")

    razorpay_payment_id: str
    razorpay_signature: str
    razorpay_order_id: str | None = None
    razorpay_subscription_id: str | None = None

    @model_validator(mode="after")
    def _exactly_one_of_order_or_subscription(self) -> "CheckoutVerifyRequest":
        if bool(self.razorpay_order_id) == bool(self.razorpay_subscription_id):
            raise ValueError("Exactly one of razorpay_order_id or razorpay_subscription_id is required")
        return self


class CheckoutVerifyResponse(BaseModel):
    verified: Literal[True] = True


class PaymentSessionSummary(BaseModel):
    id: UUID
    amount: int
    currency: str


class SubscriptionSessionSummary(BaseModel):
    id: UUID
    plan: str
    renewal_mode: str
    next_billing: str | None = None


CheckoutSessionState = Literal["CREATED", "VERIFYING", "PENDING", "PAID", "FAILED", "EXPIRED", "CANCELLED"]


class CheckoutSessionResponse(BaseModel):
    """`GET /checkout/session/{id}` — the endpoint the post-checkout
    success/failure page is built directly on. Speaks product language, not
    raw DB status codes: one `state` enum instead of booleans, nested
    `payment`/`subscription` summaries instead of a flat field bag."""

    state: CheckoutSessionState
    payment: PaymentSessionSummary | None = None
    subscription: SubscriptionSessionSummary | None = None
    failure_reason: str | None = None
    # Server-computed, not left for the frontend to infer from `state` alone
    # — a FAILED payment isn't always retryable the same way (e.g. a
    # cancelled/expired subscription's own FAILED-adjacent states aren't),
    # and the eligibility rule belongs in one place. See
    # `CheckoutSessionService` for the current rule; matches
    # `POST /payments/{id}/retry`'s scope once Phase 4 ships it.
    retry_allowed: bool = False
