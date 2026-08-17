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
from app.schemas.plan import PlanCreateRequest, PlanDuplicateRequest, PlanUpdateRequest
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


# --------------------------------------------------------------------
# Free Plan (Super Admin Control Plane project, §6f/§6g/D2 — approved):
# reuses `PlanAdminService`, not a parallel service. Registered BEFORE
# `PATCH /{plan_id}` below — same routing-order reasoning as
# payment-service's own `/internal/plans/free` alias (see that module's
# comment): `{plan_id}` matches any non-slash segment, so `/plans/free`
# must be tried first or a request would 404/422 against the wrong route.
# The ONE deliberate difference from every other plan route: the PATCH
# permission is `plans.free.write`, not `plans.write` — `plans.write` is
# granted to ADMIN+SUPER_ADMIN today, but the Free plan affects every
# free-tier user platform-wide, so editing it is SUPER_ADMIN-only (see the
# RBAC migration seeding this permission with zero explicit role grants —
# SUPER_ADMIN holds it implicitly).
# --------------------------------------------------------------------
@router.get("/free")
async def get_free_plan(
    admin_id=Depends(require_permission("plans.read")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.get_free_plan(admin_id=admin_id)
    return success_response(data=result.get("data"))


@router.patch("/free")
async def update_free_plan(
    payload: PlanUpdateRequest,
    admin_id=Depends(require_permission("plans.free.write")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.update_free_plan(admin_id=admin_id, changes=payload.to_changes())
    return success_response(data=result.get("data"), message="Free plan updated")


@router.patch("/{plan_id}")
async def update_plan(
    plan_id: str,
    payload: PlanUpdateRequest,
    admin_id=Depends(require_permission("plans.write")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.update_plan(admin_id=admin_id, plan_id=plan_id, changes=payload.to_changes())
    return success_response(data=result.get("data"), message="Plan updated")


@router.post("/{plan_id}/duplicate")
async def duplicate_plan(
    plan_id: str,
    payload: PlanDuplicateRequest,
    admin_id=Depends(require_permission("plans.write")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.duplicate_plan(
        admin_id=admin_id, plan_id=plan_id, new_slug=payload.new_slug, new_name=payload.new_name
    )
    return success_response(data=result.get("data"), message="Plan duplicated")


@router.patch("/{plan_id}/archive")
async def archive_plan(
    plan_id: str,
    # `plans.delete` — deliberately the same permission that gates
    # restore/delete below (see the Gate 4 migration's docstring: "Archive,
    # restore, or delete a plan" was seeded as one code covering all three,
    # each having platform-wide blast radius beyond a single plan's fields).
    admin_id=Depends(require_permission("plans.delete")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.archive_plan(admin_id=admin_id, plan_id=plan_id)
    return success_response(data=result.get("data"), message="Plan archived")


@router.patch("/{plan_id}/restore")
async def restore_plan(
    plan_id: str,
    admin_id=Depends(require_permission("plans.delete")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.restore_plan(admin_id=admin_id, plan_id=plan_id)
    return success_response(data=result.get("data"), message="Plan restored")


@router.delete("/{plan_id}")
async def delete_plan(
    plan_id: str,
    # Reference protection (can't delete a plan any subscription has ever
    # used) lives entirely in payment-service — see `PlanAdminService`'s
    # own docstring. A `409` from there passes straight through, unchanged.
    admin_id=Depends(require_permission("plans.delete")),
    service: PlanAdminService = Depends(get_plan_admin_service),
) -> dict:
    result = await service.delete_plan(admin_id=admin_id, plan_id=plan_id)
    return success_response(data=result.get("data"), message="Plan deleted")
