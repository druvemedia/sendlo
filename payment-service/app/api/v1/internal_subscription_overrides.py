"""`/api/v1/internal/users/{id}/entitlement-overrides`,
`/api/v1/internal/subscriptions/{id}/entitlement-overrides` (deprecated
compatibility alias), and `/api/v1/internal/subscriptions/admin-assign` —
Usage & Limits Tracking, Phase 3 / Admin Control Plane project. Admin-scoped,
credential-gated exactly like `internal_plan.py` (not registered in nginx's
public ingress — internal-network-only).

Overrides are user-keyed (see `SubscriptionEntitlementOverride`'s own
docstring and docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §8a) — the
`/users/{user_id}/entitlement-overrides` routes are the primary surface.
The `/subscriptions/{subscription_id}/entitlement-overrides` routes are kept
as a deprecated, backward-compatible alias for admin-service's transition
window (§11 of the plan): they resolve `subscription_id` -> `user_id` then
delegate to the exact same service methods, so both paths always agree.
Planned for removal once admin-service has migrated to the user-keyed
routes — do not build new callers against the subscription-keyed form.

The admin-assign/admin-cancel routes are a separate concern living in this
same file because they're both "admin-initiated subscription-level actions"
with no Razorpay/checkout involvement.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import (
    get_admin_purge_service,
    get_admin_service_caller,
    get_db,
    get_entitlement_override_service,
    get_subscription_service,
)
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.internal_admin import (
    AdminAssignPlanRequest,
    AdminCancelSubscriptionRequest,
    EntitlementOverrideRequest,
    EntitlementOverrideResponse,
    InternalSubscriptionResponse,
)
from app.services.admin_purge_service import AdminPurgeService
from app.services.entitlement_override_service import EntitlementOverrideService
from app.services.subscription_service import SubscriptionService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


@router.get("/users/{user_id}/entitlement-overrides")
async def get_user_entitlement_override(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    override = await service.get_override(user_id=user_id)
    return success_response(data=EntitlementOverrideResponse(**override).model_dump(mode="json") if override else None)


@router.put("/users/{user_id}/entitlement-overrides")
async def set_user_entitlement_override(
    user_id: uuid.UUID,
    payload: EntitlementOverrideRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    override = await service.set_override(
        user_id=user_id,
        admin_user_id=caller.admin_user_id,
        limits_override=payload.limits_override,
        features_override=payload.features_override,
        note=payload.note,
    )
    return success_response(
        data=EntitlementOverrideResponse(**override).model_dump(mode="json"), message="Entitlement override set"
    )


@router.delete("/users/{user_id}/entitlement-overrides")
async def delete_user_entitlement_override(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    deleted = await service.delete_override(user_id=user_id)
    return success_response(
        data={"deleted": deleted},
        message="Entitlement override removed" if deleted else "No entitlement override existed",
    )


async def _resolve_user_id_for_subscription(subscription_id: uuid.UUID, db: AsyncSession) -> uuid.UUID:
    subscription = await SubscriptionRepository(db).get_by_id(subscription_id)
    if subscription is None:
        raise NotFoundException("Subscription not found")
    return subscription.user_id


@router.get("/subscriptions/{subscription_id}/entitlement-overrides")
async def get_entitlement_override(
    subscription_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    """Deprecated — see module docstring. Delegates to the user-keyed path."""
    user_id = await _resolve_user_id_for_subscription(subscription_id, db)
    override = await service.get_override(user_id=user_id)
    return success_response(data=EntitlementOverrideResponse(**override).model_dump(mode="json") if override else None)


@router.put("/subscriptions/{subscription_id}/entitlement-overrides")
async def set_entitlement_override(
    subscription_id: uuid.UUID,
    payload: EntitlementOverrideRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    """Deprecated — see module docstring. Delegates to the user-keyed path."""
    user_id = await _resolve_user_id_for_subscription(subscription_id, db)
    override = await service.set_override(
        user_id=user_id,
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
    db: AsyncSession = Depends(get_db),
    service: EntitlementOverrideService = Depends(get_entitlement_override_service),
) -> dict:
    """Deprecated — see module docstring. Delegates to the user-keyed path."""
    user_id = await _resolve_user_id_for_subscription(subscription_id, db)
    deleted = await service.delete_override(user_id=user_id)
    return success_response(
        data={"deleted": deleted},
        message="Entitlement override removed" if deleted else "No entitlement override existed",
    )


@router.delete("/users/{user_id}/purge")
async def purge_user(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """One step of admin-service's cross-service user hard-delete saga —
    see `app/services/admin_purge_service.py` for the retention policy
    (entitlement overrides hard-deleted; payments never touched;
    subscriptions hard-deleted only if they have zero payment history).
    Never called directly by a human; no reason/confirmation parameter of
    its own, since that confirmation already happened once at the saga's
    entry point in admin-service."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Payment-service data purged")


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


@router.delete("/subscriptions/{subscription_id}")
async def hard_delete_subscription(
    subscription_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    subscription_service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    """Super Admin Control Plane project (Part C2) — physical row removal,
    distinct from `admin-cancel` above (a state transition; the row and
    payment history remain). See `SubscriptionService.hard_delete_subscription`
    for the CANCELLED/EXPIRED-only + zero-payment-history guard."""
    await subscription_service.hard_delete_subscription(
        subscription_id=subscription_id, admin_user_id=caller.admin_user_id
    )
    return success_response(data={"deleted": True}, message="Subscription deleted")


# ------------------------------------------------------------------
# Sendlo V1.1.3 — account deletion billing (admin-service worker only).
# ------------------------------------------------------------------
class _RenewalProtectionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    renewal_before: datetime


@router.post("/users/{user_id}/subscriptions/cancel-for-deletion")
async def cancel_subscriptions_for_deletion(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    subscription_service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    """Saga step `payment-service:subscription-cancel` (request is DELETING):
    cancel every Razorpay AUTO mandate, verified with the provider. 502 (and
    the saga retries) whenever a cancellation cannot be confirmed."""
    result = await subscription_service.cancel_for_account_deletion(user_id=user_id, phase="deletion")
    return success_response(data=result, message="Recurring billing stopped")


@router.post("/users/{user_id}/subscriptions/renewal-protection")
async def protect_renewal_for_deletion_request(
    user_id: uuid.UUID,
    payload: _RenewalProtectionRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    subscription_service: SubscriptionService = Depends(get_subscription_service),
) -> dict:
    """Final audit §4.5 exception: while a deletion request is PENDING or
    APPROVED, cancel (verified) only AUTO subscriptions whose next charge
    would fall before `renewal_before` (the request's deadline + 1 day)."""
    result = await subscription_service.cancel_for_account_deletion(
        user_id=user_id, phase="renewal_protection", renewal_before=payload.renewal_before
    )
    return success_response(data=result, message="Renewal protection applied")
