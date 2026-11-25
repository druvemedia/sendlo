"""`/subscription` routes: the current user's subscription, cancel/resume,
and (Payment Service 2.0) manual renewal."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_checkout_service, get_current_user_id, get_subscription_service, get_unrestricted_user_id
from app.schemas.subscription import PlanChangeRequest, SubscriptionCancelRequest, SubscriptionResponse
from app.services.checkout_service import CheckoutService
from app.services.subscription_service import SubscriptionService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def get_subscription(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    subscription = await service.get_current_subscription(user_id=user_id)
    return success_response(data=SubscriptionResponse.model_validate(subscription).model_dump(mode="json"))


@router.post("/cancel")
async def cancel_subscription(
    payload: SubscriptionCancelRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    subscription = await service.cancel_subscription(
        user_id=user_id, cancel_at_period_end=payload.cancel_at_period_end
    )
    return success_response(
        message="Subscription cancelled" if not payload.cancel_at_period_end else "Subscription will cancel at period end",
        data=SubscriptionResponse.model_validate(subscription).model_dump(mode="json"),
    )


@router.post("/resume")
async def resume_subscription(
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: re-arms a mandate's renewal
    service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    subscription = await service.resume_subscription(user_id=user_id)
    return success_response(
        message="Subscription resumed", data=SubscriptionResponse.model_validate(subscription).model_dump(mode="json")
    )


@router.post("/manual-renew", status_code=201)
async def manual_renew_subscription(
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: may create a Razorpay order/mandate/payment
    service: CheckoutService = Depends(get_checkout_service),
) -> dict:
    """Creates a fresh Razorpay order to renew the caller's existing
    `renewal_mode=MANUAL` subscription — same Checkout.js `order_id` widget
    flow as any other order, hand the response to the frontend the same way.
    Lives on `CheckoutService` (this is fundamentally a checkout action, not
    a state mutation) despite the `/subscription` prefix, since that's where
    every other Razorpay-order-creation code path already lives.
    """
    result = await service.create_manual_renewal(user_id=user_id)
    return success_response(message="Renewal order created", data=result.model_dump(mode="json"))


@router.post("/change-plan", status_code=201)
async def change_plan(
    payload: PlanChangeRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1: may create a Razorpay order/mandate/payment
    service: CheckoutService = Depends(get_checkout_service),
) -> dict:
    """Upgrade or downgrade. `effective="next_cycle"` (default) works for
    both directions and both renewal modes — nothing to pay right now, the
    change is scheduled. `effective="immediate"` is upgrade-only (full new-
    plan price, charged now; a downgrade with `immediate` is rejected)."""
    result = await service.create_plan_change(
        user_id=user_id, new_plan_id=payload.plan_id, effective=payload.effective
    )
    return success_response(message="Plan change created", data=result.model_dump(mode="json"))
