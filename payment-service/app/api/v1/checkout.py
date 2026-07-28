"""`/checkout/order` — creates a Razorpay order (one-time plans) or a
Razorpay subscription (recurring plans), depending on the referenced
plan's `billing_interval`. Rate-limited (IP-scoped, fixed window) since
this is the one endpoint that calls out to Razorpay on every request.
"""

import uuid

from fastapi import APIRouter, Depends, Header, status

from app.api.deps import checkout_rate_limiter, get_checkout_service, get_current_user_id
from app.schemas.checkout import CheckoutRequest
from app.services.checkout_service import CheckoutService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("/order", status_code=status.HTTP_201_CREATED, dependencies=[Depends(checkout_rate_limiter)])
async def create_checkout_order(
    payload: CheckoutRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: CheckoutService = Depends(get_checkout_service),
) -> dict:
    # No client-supplied key still gets duplicate-submit protection: falling
    # back to a plan-scoped (not random) key means two rapid clicks for the
    # same plan collide on the same Redis lock/cached-response, rather than
    # each minting an unprotected new key. A deliberate second checkout for
    # a *different* plan is unaffected.
    key = idempotency_key or f"auto:{payload.plan_id}"
    result = await service.create_checkout(user_id=user_id, plan_id=payload.plan_id, idempotency_key=key)
    return success_response(message="Checkout created", data=result.model_dump(mode="json"))
