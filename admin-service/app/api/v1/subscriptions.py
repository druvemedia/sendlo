"""`/api/v1/admin/subscriptions/*` — proxies to payment-service's
`/api/v1/internal/subscriptions`. Listing/reading is unrestricted read
access (`subscriptions.read`); every mutation (per-subscription entitlement
overrides, manual Enterprise plan assignment, and — Admin Cancel + Refund —
admin-initiated cancellation with an optional Razorpay refund) is gated by
the same `subscriptions.write` permission, same blast-radius reasoning as
the other two. Cancellation is always immediate (no `cancel_at_period_end`
option here, unlike the creator-facing endpoint); a requested refund only
initiates it at Razorpay — actual completion is still confirmed by the
existing `refund.processed` webhook, unchanged by this."""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    get_entitlement_override_admin_service,
    get_payment_service_client,
    require_permission,
)
from app.clients.payment_service_client import PaymentServiceClient
from app.core.config import get_settings
from app.schemas.entitlement_override import (
    AdminAssignPlanRequest,
    AdminCancelSubscriptionRequest,
    EntitlementOverrideRequest,
)
from app.services.entitlement_override_admin_service import EntitlementOverrideAdminService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/subscriptions")
settings = get_settings()


@router.get("")
async def list_subscriptions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    status: str | None = Query(default=None),
    admin_id=Depends(require_permission("subscriptions.read")),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> dict:
    result = await client.list_subscriptions(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, status=status
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/summary")
async def get_subscriptions_summary(
    admin_id=Depends(require_permission("subscriptions.read")),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> dict:
    """Super Admin Control Plane project, Part J — live count of
    subscriptions per status (ACTIVE/TRIAL/PAST_DUE/CANCELLED/EXPIRED/
    PENDING), straight passthrough from payment-service."""
    result = await client.get_subscriptions_summary(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))
    return success_response(data=result.get("data"))


@router.get("/{subscription_id}/entitlement-overrides")
async def get_entitlement_override(
    subscription_id: str,
    admin_id=Depends(require_permission("subscriptions.read")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.get_override(admin_id=admin_id, subscription_id=subscription_id)
    return success_response(data=result.get("data"))


@router.put("/{subscription_id}/entitlement-overrides")
async def set_entitlement_override(
    subscription_id: str,
    payload: EntitlementOverrideRequest,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.set_override(
        admin_id=admin_id, subscription_id=subscription_id, override=payload.model_dump()
    )
    return success_response(data=result.get("data"), message="Entitlement override set")


@router.delete("/{subscription_id}/entitlement-overrides")
async def delete_entitlement_override(
    subscription_id: str,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.delete_override(admin_id=admin_id, subscription_id=subscription_id)
    return success_response(data=result.get("data"), message="Entitlement override removed")


@router.post("/admin-assign")
async def admin_assign_plan(
    payload: AdminAssignPlanRequest,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.admin_assign_plan(admin_id=admin_id, user_id=payload.user_id, plan_id=payload.plan_id)
    return success_response(data=result.get("data"), message="Plan assigned")


@router.post("/{subscription_id}/cancel")
async def admin_cancel_subscription(
    subscription_id: str,
    payload: AdminCancelSubscriptionRequest,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.admin_cancel_subscription(
        admin_id=admin_id, subscription_id=subscription_id, refund=payload.refund, reason=payload.reason
    )
    return success_response(data=result.get("data"), message="Subscription cancelled")


@router.delete("/{subscription_id}")
async def hard_delete_subscription(
    subscription_id: str,
    # `subscriptions.hard_delete` — SUPER_ADMIN only (zero explicit role
    # grants, see the `f6a1c9d3e872` migration). Deliberately separate
    # from `subscriptions.write` (cancel/admin-assign, ADMIN-held) — this
    # is irreversible.
    admin_id=Depends(require_permission("subscriptions.hard_delete")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    """Cancel and Delete are NOT the same operation (spec §7). Cancel
    (above) leaves the subscription historically available; this
    physically removes the row — blocked (409) unless the subscription is
    already CANCELLED/EXPIRED and has zero payment history, enforced in
    payment-service's `SubscriptionService.hard_delete_subscription`."""
    result = await service.hard_delete_subscription(admin_id=admin_id, subscription_id=subscription_id)
    return success_response(data=result.get("data"), message="Subscription deleted")
