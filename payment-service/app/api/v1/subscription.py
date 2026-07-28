"""`/subscription` routes: the current user's subscription, and cancel/resume."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_subscription_service
from app.schemas.subscription import SubscriptionCancelRequest, SubscriptionResponse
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
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    subscription = await service.resume_subscription(user_id=user_id)
    return success_response(
        message="Subscription resumed", data=SubscriptionResponse.model_validate(subscription).model_dump(mode="json")
    )
