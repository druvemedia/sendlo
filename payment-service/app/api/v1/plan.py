"""`/plans` routes. Read-only — no plan-authoring API (see
`app/scripts/seed_plans.py`)."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_plan_service
from app.schemas.plan import PlanResponse
from app.services.plan_service import PlanService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def list_plans(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PlanService = Depends(get_plan_service),
) -> dict:
    plans = await service.list_active_plans()
    return success_response(data=[PlanResponse.model_validate(p).model_dump(mode="json") for p in plans])


@router.get("/{plan_id}")
async def get_plan(
    plan_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PlanService = Depends(get_plan_service),
) -> dict:
    plan = await service.get_plan(plan_id)
    return success_response(data=PlanResponse.model_validate(plan).model_dump(mode="json"))
