"""`/api/v1/internal/review/businesses/{id}/context` — the SUPER_ADMIN
context layer, written by a super admin via admin-service's audited proxy.

Gated by the shared `ADMIN_SERVICE_CREDENTIAL` (`get_admin_service_caller`),
never a creator JWT, and given no public Nginx location — same posture as
every other service's `/internal/*` routes.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_business_context_service
from app.schemas.business_context import BusinessContextContent, BusinessContextVersionResponse
from app.services.business_context_service import BusinessContextService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")


@router.put("/review/businesses/{business_id}/context")
async def upsert_super_admin_context(
    business_id: uuid.UUID,
    payload: BusinessContextContent,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: BusinessContextService = Depends(get_business_context_service),
) -> dict:
    """Create a new SUPER_ADMIN context version and make it active. Records
    the acting admin (`created_by_admin_id`) for provenance. Does not touch
    the BUSINESS_OWNER layer."""
    version = await service.upsert_admin_version(
        business_id=business_id,
        admin_id=caller.admin_user_id,
        content=payload.model_dump(exclude_unset=True),
    )
    return success_response(
        data=BusinessContextVersionResponse.model_validate(version).model_dump(mode="json"),
        message="Super-admin business context saved",
    )
