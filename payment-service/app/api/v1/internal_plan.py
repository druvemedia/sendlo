"""`/api/v1/internal/plans` — admin-scoped plan authoring.

Consumed exclusively by admin-service (Admin Panel Phase 0 audit, Section
E/Q). Authenticated with `get_admin_service_caller` (the shared
`ADMIN_SERVICE_CREDENTIAL`), NOT the creator JWT dependency `plan.py`
uses. Not registered in `infra/nginx/conf.d/sendlo.conf`'s public ingress
— internal-network-only, same trust boundary as every other
`/api/v1/internal/*` route.

This is the ONLY plan-authoring surface in the codebase — `app/scripts/
seed_plans.py` remains how the initial catalog gets seeded, but this is
now how it's edited or extended afterward. See `AdminPlanService` for the
AUTO-subscriber repricing caveat.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_plan_service, get_admin_service_caller
from app.schemas.internal_admin import (
    InternalPlanCreateRequest,
    InternalPlanDuplicateRequest,
    InternalPlanResponse,
    InternalPlanUpdateRequest,
)
from app.services.admin_plan_service import AdminPlanService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/plans")
async def list_plans(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plans = await service.list_plans()
    data = [InternalPlanResponse.model_validate(plan).model_dump(mode="json") for plan in plans]
    return success_response(data=data)


# --------------------------------------------------------------------
# `/plans/free` convenience alias (Super Admin Control Plane project,
# Free Plan §6g/D2 — approved): resolves `slug="free"` to its id and
# delegates to the exact same `get_plan_by_slug`/`update_plan` service
# methods every other plan route uses — no parallel Free-Plan-only
# service/schema. Deliberately registered BEFORE `PATCH /plans/{plan_id}`
# below: Starlette matches routes in registration order, and `{plan_id}`
# is typed `uuid.UUID` — if `/plans/{plan_id}` were registered first, a
# `PATCH /plans/free` request would match that route's path pattern
# first (any non-slash segment matches `{plan_id}`) and then fail UUID
# coercion with a 422, never reaching this alias. The only thing
# admin-service does differently for these two routes is the permission
# it requires (`plans.free.write` instead of `plans.write`) before ever
# reaching here.
# --------------------------------------------------------------------
@router.get("/plans/free")
async def get_free_plan(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.get_plan_by_slug("free")
    return success_response(data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"))


@router.patch("/plans/free")
async def update_free_plan(
    payload: InternalPlanUpdateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.get_plan_by_slug("free")
    updated = await service.update_plan(
        admin_user_id=caller.admin_user_id, action_id=caller.action_id, plan_id=plan.id, changes=payload.to_changes()
    )
    return success_response(
        data=InternalPlanResponse.model_validate(updated).model_dump(mode="json"), message="Free plan updated"
    )


@router.post("/plans")
async def create_plan(
    payload: InternalPlanCreateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.create_plan(
        admin_user_id=caller.admin_user_id, action_id=caller.action_id, data=payload.model_dump()
    )
    return success_response(
        data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"), message="Plan created"
    )


@router.patch("/plans/{plan_id}")
async def update_plan(
    plan_id: uuid.UUID,
    payload: InternalPlanUpdateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.update_plan(
        admin_user_id=caller.admin_user_id, action_id=caller.action_id, plan_id=plan_id, changes=payload.to_changes()
    )
    return success_response(
        data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"), message="Plan updated"
    )


@router.post("/plans/{plan_id}/duplicate")
async def duplicate_plan(
    plan_id: uuid.UUID,
    payload: InternalPlanDuplicateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.duplicate_plan(
        admin_user_id=caller.admin_user_id,
        action_id=caller.action_id,
        plan_id=plan_id,
        new_slug=payload.new_slug,
        new_name=payload.new_name,
    )
    return success_response(
        data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"), message="Plan duplicated"
    )


@router.patch("/plans/{plan_id}/archive")
async def archive_plan(
    plan_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.archive_plan(admin_user_id=caller.admin_user_id, action_id=caller.action_id, plan_id=plan_id)
    return success_response(data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"), message="Plan archived")


@router.patch("/plans/{plan_id}/restore")
async def restore_plan(
    plan_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    plan = await service.restore_plan(admin_user_id=caller.admin_user_id, action_id=caller.action_id, plan_id=plan_id)
    return success_response(data=InternalPlanResponse.model_validate(plan).model_dump(mode="json"), message="Plan restored")


@router.delete("/plans/{plan_id}")
async def delete_plan(
    plan_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPlanService = Depends(get_admin_plan_service),
) -> dict:
    await service.delete_plan(admin_user_id=caller.admin_user_id, action_id=caller.action_id, plan_id=plan_id)
    return success_response(data={"deleted": True}, message="Plan deleted")
