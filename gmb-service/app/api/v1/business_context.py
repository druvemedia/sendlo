"""`/gmb/locations/{id}/context` routes — admin-managed, manual-only business
context (Phase 1 constraint, see `GmbBusinessContext`'s model docstring).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_business_context_service, get_current_user_id
from app.schemas.business_context import BusinessContextResponse, BusinessContextUpsertRequest
from app.services.business_context_service import BusinessContextService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/gmb/locations/{location_id}/context")
async def get_context(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    context_service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    context = await context_service.get(user_id=user_id, location_id=location_id)
    return success_response(
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json") if context else None
    )


@router.put("/gmb/locations/{location_id}/context")
async def upsert_context(
    location_id: uuid.UUID,
    payload: BusinessContextUpsertRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    context_service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    """Full replace of every field present in the request body. Fields the
    caller omits are left unchanged (`exclude_unset`) rather than cleared —
    an admin filling this in across several edits shouldn't have to resend
    every field each time.
    """
    context = await context_service.upsert(
        user_id=user_id,
        location_id=location_id,
        admin_id=None,  # Phase 1: no admin-service integration yet — see architecture doc, Files To Change.
        **payload.model_dump(exclude_unset=True),
    )
    return success_response(
        message="Business context saved",
        data=BusinessContextResponse.model_validate(context).model_dump(mode="json"),
    )
