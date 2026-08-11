"""`/api/v1/admin/plans/*` — proxies to payment-service's
`/api/v1/internal/plans` (see
`payment-service/app/api/v1/internal_plan.py`). List/read need
`plans.read`; create/update need `plans.write` — the one mutation route in
the Admin MVP (Admin Panel Phase 0 audit, Section E/Q).

Create/update go through `PlanAdminService`, not the raw
`PaymentServiceClient`, so every mutation attempt — success or failure —
lands in admin-service's own `admin_audit_log` (Admin Panel Phase 1.1
hardening, Phase 1: this was previously a visibility gap — payment-service
recorded these, but the Admin Panel's own Audit Logs screen had no way to
see them).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_payment_service_client, get_plan_admin_service, require_permission
from app.clients.payment_service_client import PaymentServiceClient
from app.schemas.plan import PlanCreateRequest, PlanUpdateRequest
from app.services.plan_admin_service import PlanAdminService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/plans")


@router.get("")
async def list_plans(
    admin_id=Depends(require_permission("plans.read")),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> dict:
    result = await client.list_plans(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))
    return success_response(data=result.get("data"))


@router.post("")
async def create_plan(
    payload: PlanCreateRequest,
    admin_id=Depends(require_permission("plans.write")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.create_plan(admin_id=admin_id, plan=payload.model_dump())
    return success_response(data=result.get("data"), message="Plan created")


@router.patch("/{plan_id}")
async def update_plan(
    plan_id: str,
    payload: PlanUpdateRequest,
    admin_id=Depends(require_permission("plans.write")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.update_plan(admin_id=admin_id, plan_id=plan_id, changes=payload.to_changes())
    return success_response(data=result.get("data"), message="Plan updated")
