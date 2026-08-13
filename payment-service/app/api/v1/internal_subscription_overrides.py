"""`/api/v1/internal/subscriptions/{id}/entitlement-overrides` and
`/api/v1/internal/subscriptions/admin-assign` — Usage & Limits Tracking,
Phase 3. Admin-scoped, credential-gated exactly like `internal_plan.py`
(not registered in nginx's public ingress — internal-network-only).

Two separate concerns living in one file because they're both
"admin-initiated subscription-level entitlement actions" with no
Razorpay/checkout involvement: setting/removing a per-subscription
override, and assigning a subscription directly to a plan (the Enterprise
manual-assignment path) with no self-serve checkout at all.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_db, get_entitlement_override_service, get_subscription_service
from app.repositories.plan_repository import PlanRepository
from app.schemas.internal_admin import (
    AdminAssignPlanRequest,
    AdminCancelSubscriptionRequest,
    EntitlementOverrideRequest,
    EntitlementOverrideResponse,
    InternalSubscriptionResponse,
)
from app.services.entitlement_override_service import EntitlementOverrideService
from app.services.subscription_service import SubscriptionService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


@router.get("/subscriptions/{subscription_id}/entitlement-overrides")
async def get_entitlement_override(
    subscription_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    override = await service.get_override(subscription_id=subscription_id)
    return success_response(data=EntitlementOverrideResponse(**override).model_dump(mode="json") if override else None)


@router.put("/subscriptions/{subscription_id}/entitlement-overrides")
async def set_entitlement_override(
    subscription_id: uuid.UUID,
    payload: EntitlementOverrideRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    override = await service.set_override(
        subscription_id=subscription_id,
        admin_user_id=caller.admin_user_id,
        limits_override=payload.limits_override,
        features_override=payload.features_override,
        note=payload.note,
    )
    return success_response(
        data=EntitlementOverrideResponse(**override).model_dump(mode="json"), message="Entitlement override set"
    )


@router.delete("/subscriptions/{subscription_id}/entitlement-overrides")
async def delete_entitlement_override(
    subscription_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    deleted = await service.delete_override(subscription_id=subscription_id)
    return success_response(
        data={"deleted": deleted},
        message="Entitlement override removed" if deleted else "No entitlement override existed",
    )


@router.post("/subscriptions/admin-assign")
async def admin_assign_plan(
    payload: AdminAssignPlanRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
    subscription_service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    plan = await PlanRepository(db).get_by_id(payload.plan_id)
    if plan is None:
        raise NotFoundException("Plan not found")

    subscription = await subscription_service.admin_assign_plan(
        user_id=payload.user_id, plan=plan, admin_user_id=caller.admin_user_id
    )
    return success_response(
        data=InternalSubscriptionResponse.model_validate(subscription).model_dump(mode="json"),
        message="Plan assigned",
    )


@router.post("/subscriptions/{subscription_id}/admin-cancel")
async def admin_cancel_subscription(
    subscription_id: uuid.UUID,
    payload: AdminCancelSubscriptionRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    subscription_service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    subscription = await subscription_service.admin_cancel_and_refund(
        subscription_id=subscription_id,
        admin_user_id=caller.admin_user_id,
        refund=payload.refund,
        reason=payload.reason,
    )
    return success_response(
        data=InternalSubscriptionResponse.model_validate(subscription).model_dump(mode="json"),
        message="Subscription cancelled",
    )
