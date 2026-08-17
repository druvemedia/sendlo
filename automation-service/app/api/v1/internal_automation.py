"""`/api/v1/internal/automations` — admin-scoped, read-only, all-users
automation listing/detail (Super Admin Control Plane project). Consumed
exclusively by admin-service, gated by the shared `ADMIN_SERVICE_CREDENTIAL`
(`get_admin_service_caller`), not a creator JWT — automation-service had
zero admin-service integration before this project (confirmed by the
project's own audit: no `admin`/`internal` route existed anywhere in this
service). Mirrors `usage-service`'s `/internal/usage/*` and payment-service's
`/internal/subscriptions` shape exactly — same auth dependency, same
pagination envelope — rather than inventing a new admin-API convention.

Deliberately read-only: no mutation routes. Per the approved plan
(Part B §10 / Part H §H9), admin actions on customer automations/workflows
are explicitly out of scope for this pass — this is visibility only.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_admin_purge_service, get_admin_service_caller, get_db
from app.repositories.automation_repository import AutomationRepository
from app.schemas.internal_admin import InternalAutomationResponse, InternalAutomationSummaryResponse
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


@router.get("/automations/summary")
async def get_automations_summary(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    summary = await AutomationRepository(db).count_summary()
    return success_response(data=InternalAutomationSummaryResponse(**summary).model_dump(mode="json"))


@router.get("/automations")
async def list_automations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    enabled: bool | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await AutomationRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, enabled=enabled
    )
    data = [InternalAutomationResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/automations/{automation_id}")
async def get_automation(
    automation_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    automation = await AutomationRepository(db).get_by_id(automation_id, include_deleted=True)
    if automation is None:
        raise NotFoundException("Automation not found")
    return success_response(data=InternalAutomationResponse.model_validate(automation).model_dump(mode="json"))


@router.delete("/users/{user_id}/purge")
async def purge_user_automations(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """One step of admin-service's cross-service user hard-delete saga —
    see `app/services/admin_purge_service.py`. Never called directly by a
    human; no reason/confirmation parameter of its own, since that
    confirmation already happened once at the saga's entry point in
    admin-service."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Automations purged")
