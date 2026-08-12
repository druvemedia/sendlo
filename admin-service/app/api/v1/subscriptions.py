"""`/api/v1/admin/subscriptions/*` — proxies to payment-service's
`/api/v1/internal/subscriptions`. Listing/reading is unrestricted read
access (`subscriptions.read`); cancelling/refunding a subscription remains
explicitly deferred past the Admin MVP (Admin Panel Phase 0 audit, Section
Q), but Usage & Limits Tracking Phase 3 adds two narrowly-scoped mutations
gated by a new `subscriptions.write` permission: per-subscription
entitlement overrides and manual Enterprise plan assignment — neither
touches cancellation/refund/billing state."""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import (
    get_entitlement_override_admin_service,
    get_payment_service_client,
    require_permission,
)
from app.clients.payment_service_client import PaymentServiceClient
from app.core.config import get_settings
from app.schemas.entitlement_override import AdminAssignPlanRequest, EntitlementOverrideRequest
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
