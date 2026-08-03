"""`/plans` routes. Read-only — no plan-authoring API (see
`app/scripts/seed_plans.py`)."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_billing_service, get_current_user_id, get_plan_service
from app.core.config import get_settings
from app.schemas.plan import PlanResponse
from app.services.billing_service import BillingService
from app.services.plan_service import PlanService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def list_plans(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PlanService = Depends(get_plan_service),
) -> dict:
    """The single catalog endpoint powering pricing/comparison/upgrade/
    billing pages (Payment Service 2.0.1) — `{features, plans}`, `plans`
    including the synthesized Free and Enterprise entries alongside every
    real, purchasable plan. See `PlanService.list_catalog`."""
    result = await service.list_catalog(settings=get_settings())
    return success_response(data=result.model_dump(mode="json"))


@router.get("/current")
async def get_current_plan(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BillingService = Depends(get_billing_service),
) -> dict:
    """Registered before `/{plan_id}` — a literal path segment must win over
    the UUID-typed dynamic route, same convention as automation-service's
    `/automation/media-status`."""
    result = await service.get_current_plan(user_id=user_id, settings=get_settings())
    return success_response(data=result.model_dump(mode="json"))


@router.get("/{plan_id}")
async def get_plan(
    plan_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: PlanService = Depends(get_plan_service),
) -> dict:
    plan = await service.get_plan(plan_id)
    return success_response(data=PlanResponse.model_validate(plan).model_dump(mode="json"))
