"""`/api/v1/review/businesses/{id}/context` — creator-JWT management of the
BUSINESS_OWNER context layer.

The console can only ever create/activate its own (`BUSINESS_OWNER`)
versions. The SUPER_ADMIN layer is written through the admin-service-proxied
`/api/v1/internal/*` route (see `app/api/v1/internal/business_context.py`).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_business_context_service, get_current_user_id, get_unrestricted_user_id
from app.models.enums import ContextSource
from app.schemas.business_context import (
    BusinessContextContent,
    BusinessContextResponse,
    BusinessContextVersionResponse,
)
from app.services.business_context_service import BusinessContextService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


def _v(version) -> dict:
    return BusinessContextVersionResponse.model_validate(version).model_dump(mode="json")


@router.get("/businesses/{business_id}/context")
async def get_context(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    versions, active = await service.get_for_owner(user_id=user_id, business_id=business_id)
    payload = BusinessContextResponse(
        versions=[BusinessContextVersionResponse.model_validate(v) for v in versions],
        active_owner=active[ContextSource.BUSINESS_OWNER],
        active_super_admin=active[ContextSource.SUPER_ADMIN],
    )
    return success_response(data=payload.model_dump(mode="json"))


@router.post("/businesses/{business_id}/context")
async def create_context_version(
    business_id: uuid.UUID,
    payload: BusinessContextContent,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    """Creates a new BUSINESS_OWNER version and makes it the active one.
    History is never mutated — reverting is an `activate` call away."""
    version = await service.create_owner_version(
        user_id=user_id, business_id=business_id, content=payload.model_dump(exclude_unset=True)
    )
    return success_response(data=_v(version), message="Business context saved")


@router.post("/businesses/{business_id}/context/{version_id}/activate")
async def activate_context_version(
    business_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    version = await service.activate_owner_version(
        user_id=user_id, business_id=business_id, version_id=version_id
    )
    return success_response(data=_v(version), message="Business context version activated")
