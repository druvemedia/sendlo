"""GMB-AUTOFIX M2.5: `/api/v1/internal/gmb/fixes/*` — two-person manual resolution of W5 fixes (writes that may be
on Google but can no longer be reconciled by reading), and the administrator view of them.

admin-service credential only (`get_admin_service_caller`: bearer credential, `X-Admin-Service-Identity:
admin-service`, `X-Admin-User-ID`), no nginx location for `/api/v1/internal/*`. Which administrators may call these
is admin-service's dedicated RBAC permission; the acting administrator is ALWAYS the `X-Admin-User-ID` header that came
with that credential, never a body field — trusted because of the credential, not authenticated here (the credential
is shared by every service today; runbook §3.3, "Trust model") (bodies reject unknown fields, so `requested_by` / `approved_by` can't even be sent). No route
here calls Google, claims, executes or re-sends anything. See `app/services/fix/resolution.py`.
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.api.deps import get_admin_service_caller, get_fix_resolution_service
from app.models.gmb_audit_fix_resolution import EVIDENCE_REF_PATTERN, REASON_PATTERN
from app.services.fix.resolution import AdminActor, GmbFixResolutionService
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()

Outcome = Literal["applied", "not_applied"]
Reason = Annotated[str, StringConstraints(pattern=REASON_PATTERN, min_length=3, max_length=48)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResolutionRequestBody(_Strict):
    action: Literal["request"]
    outcome: Outcome
    evidence_method: Literal["owner_confirmed_google_ui", "google_support_case", "runbook_read_only_check"]
    evidence_ref: Annotated[str, StringConstraints(pattern=EVIDENCE_REF_PATTERN, min_length=3, max_length=64)]
    observed_at: AwareDatetime
    reason: Reason


class ResolutionApproveBody(_Strict):
    action: Literal["approve"]
    request_id: uuid.UUID
    outcome: Outcome  # must restate the requested outcome: the approver confirms what they read


class ResolutionRejectBody(_Strict):
    action: Literal["reject"]
    request_id: uuid.UUID
    reason: Reason


ResolutionBody = Annotated[ResolutionRequestBody | ResolutionApproveBody | ResolutionRejectBody,
                           Field(discriminator="action")]


def _actor(caller: AdminServiceCaller) -> AdminActor:
    return AdminActor(caller.admin_user_id, caller.action_id)


@router.post("/internal/gmb/fixes/{fix_id}/resolution", status_code=201)
async def act_on_resolution(
    fix_id: uuid.UUID,
    response: Response,
    body: ResolutionBody = Body(...),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: GmbFixResolutionService = Depends(get_fix_resolution_service),
) -> dict:
    view, created = await service.act(fix_id=fix_id, actor=_actor(caller), body=body)
    if not created:
        response.status_code = 200
    return success_response(data={"fix": view, "created": created})


@router.get("/internal/gmb/fixes/{fix_id}/resolution")
async def get_resolution(
    fix_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: GmbFixResolutionService = Depends(get_fix_resolution_service),
) -> dict:
    _actor(caller)
    return success_response(data=await service.detail(fix_id))


@router.get("/internal/gmb/fix-resolutions")
async def list_unresolved_writes(
    state: str = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: GmbFixResolutionService = Depends(get_fix_resolution_service),
) -> dict:
    _actor(caller)
    result = await service.list(state=state, limit=page_size, offset=(page - 1) * page_size)
    return success_response(data={"items": result["items"], "key_versions_in_use": result["key_versions_in_use"]},
                            metadata=ResponseMetadata(page=page, page_size=page_size, total=result["total"]))
