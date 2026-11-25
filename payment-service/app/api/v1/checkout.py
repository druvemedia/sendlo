"""`/checkout/order` — creates a Razorpay order (one-time plans) or a
Razorpay subscription (recurring plans), depending on the referenced
plan's `billing_interval`. Rate-limited (IP-scoped, fixed window) since
this is the one endpoint that calls out to Razorpay on every request.

`/checkout/verify` and `/checkout/session/{id}` (Payment Service 2.0,
Phase 1) support the post-checkout success/failure flow: Checkout.js stays
in-app (no more hosted `short_url` redirect for subscriptions — see the
plan's M1.1), `/verify` lets the success page say "confirming..." instantly
from the client-side callback signature, and `/session/{id}` is what it
actually polls for the real, webhook-confirmed outcome.
"""

import uuid

from fastapi import APIRouter, Depends, Header, status

from app.api.deps import (
    checkout_rate_limiter,
    get_checkout_service,
    get_checkout_session_service,
    get_checkout_verify_service,
    get_current_user_id,
    get_unrestricted_user_id,
)
from app.models.enums import RenewalMode
from app.schemas.checkout import CheckoutRequest, CheckoutVerifyRequest, CheckoutVerifyResponse
from app.services.checkout_service import CheckoutService
from app.services.checkout_session_service import CheckoutSessionService
from app.services.checkout_verify_service import CheckoutVerifyService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("/order", status_code=status.HTTP_201_CREATED, dependencies=[Depends(checkout_rate_limiter)])
async def create_checkout_order(
    payload: CheckoutRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: may create a Razorpay order/mandate/payment
    service: CheckoutService = Depends(get_checkout_service),
) -> dict:
    # No client-supplied key still gets duplicate-submit protection: falling
    # back to a plan-scoped (not random) key means two rapid clicks for the
    # same plan collide on the same Redis lock/cached-response, rather than
    # each minting an unprotected new key. A deliberate second checkout for
    # a *different* plan is unaffected.
    key = idempotency_key or f"auto:{payload.plan_id}"
    result = await service.create_checkout(
        user_id=user_id,
        plan_id=payload.plan_id,
        idempotency_key=key,
        renewal_mode=RenewalMode(payload.renewal_mode),
    )
    return success_response(message="Checkout created", data=result.model_dump(mode="json"))


@router.post("/verify")
async def verify_checkout(
    payload: CheckoutVerifyRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: completes a checkout
    service: CheckoutVerifyService = Depends(get_checkout_verify_service),
) -> dict:
    """Verifies Checkout.js's client-side callback signature only — never
    activates a `Payment`/`Subscription`. The webhook -> outbox worker
    remains the sole source of truth for that; see `CheckoutVerifyService`.
    """
    await service.verify(user_id=user_id, request=payload)
    return success_response(data=CheckoutVerifyResponse().model_dump(mode="json"))


@router.get("/session/{session_id}")
async def get_checkout_session(
    session_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CheckoutSessionService = Depends(get_checkout_session_service),
) -> dict:
    """`session_id` is either a `payment_id` or a `subscription_id` from
    `POST /checkout/order`'s response — the endpoint the post-checkout
    success/failure page polls."""
    result = await service.get_session(user_id=user_id, session_id=session_id)
    return success_response(data=result.model_dump(mode="json"))
