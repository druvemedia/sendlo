"""`/billing` routes — Payment Service 2.0. `/status` (Phase 3) is the
billing portal's entry point: a single call for "what should I show this
user after login." `/health` (post-Phase-5 addendum) is operational
visibility for whoever's on call, not creator-facing — unauthenticated, same
convention as this service's own base `/health` endpoint (network-level
access control, not app-level auth, is what's expected to gate this in any
real deployment)."""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_billing_health_service, get_billing_service, get_current_user_id
from app.services.billing_health_service import BillingHealthService
from app.services.billing_service import BillingService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/status")
async def get_billing_status(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BillingService = Depends(get_billing_service),
) -> dict:
    result = await service.get_status(user_id=user_id)
    return success_response(data=result.model_dump(mode="json"))


@router.get("/health")
async def get_billing_health(
    service: BillingHealthService = Depends(get_billing_health_service),
) -> dict:
    result = await service.get_health()
    return success_response(data=result.model_dump(mode="json"))
