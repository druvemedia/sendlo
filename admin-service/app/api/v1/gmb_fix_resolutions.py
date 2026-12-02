"""`/api/v1/admin/gmb/*` — GMB-AUTOFIX M2.5: two-person manual resolution of a GMB fix whose Google write may have
been applied but can no longer be checked. Proxies gmb-service's `/api/v1/internal/gmb/*`
(`app/api/v1/internal_fix_resolutions.py` there).

- List / detail: `gmb.fix_resolutions.read`.
- Request / approve / reject: `gmb.fix_resolutions.resolve`. Both granted to ZERO roles (SUPER_ADMIN only by
  default, `c9e2f4a7d815`). The requester and the approver must be two DIFFERENT administrators — gmb-service and
  its database enforce it from the administrator id forwarded here (this service's own JWT), never from the body.
  gmb-service trusts that id because of the service credential; it can't authenticate it independently (gmb runbook
  §3.3, "Trust model").

Nothing here calls Google or executes a fix: a resolution only records what an operator verified, and the gmb
worker later re-checks the waiting fix itself. See the gmb services fix staging runbook ("Manual resolution").
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.api.deps import get_gmb_fix_resolution_admin_service, require_permission
from app.services.gmb_fix_resolution_admin_service import GmbFixResolutionAdminService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/gmb")

_READ, _RESOLVE = "gmb.fix_resolutions.read", "gmb.fix_resolutions.resolve"
_REASON = r"^[a-z][a-z0-9_]{2,47}$"
_EVIDENCE_REF = r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$"

Outcome = Literal["applied", "not_applied"]
Reason = Annotated[str, StringConstraints(pattern=_REASON, min_length=3, max_length=48)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # no administrator identity can ride in the body


class RequestResolution(_Strict):
    action: Literal["request"]
    outcome: Outcome
    evidence_method: Literal["owner_confirmed_google_ui", "google_support_case", "runbook_read_only_check"]
    evidence_ref: Annotated[str, StringConstraints(pattern=_EVIDENCE_REF, min_length=3, max_length=64)]
    observed_at: AwareDatetime
    reason: Reason


class ApproveResolution(_Strict):
    action: Literal["approve"]
    request_id: uuid.UUID
    outcome: Outcome


class RejectResolution(_Strict):
    action: Literal["reject"]
    request_id: uuid.UUID
    reason: Reason


ResolutionBody = Annotated[RequestResolution | ApproveResolution | RejectResolution, Field(discriminator="action")]


def _wire(body) -> dict:
    data = body.model_dump()
    for key, value in list(data.items()):
        if isinstance(value, uuid.UUID):
            data[key] = str(value)
        elif isinstance(value, datetime):
            data[key] = value.isoformat()
    return data


@router.get("/fix-resolutions")
async def list_fix_resolutions(
    state: Literal["unresolved", "awaiting_approval", "resolved", "all"] = Query(default="all"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    admin_id: uuid.UUID = Depends(require_permission(_READ)),
    service: GmbFixResolutionAdminService = Depends(get_gmb_fix_resolution_admin_service),
) -> dict:
    result = await service.list(admin_id=admin_id, state=state, page=page, page_size=page_size)
    metadata = result.get("metadata")
    return success_response(data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None)


@router.get("/fixes/{fix_id}/resolution")
async def get_fix_resolution(
    fix_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission(_READ)),
    service: GmbFixResolutionAdminService = Depends(get_gmb_fix_resolution_admin_service),
) -> dict:
    result = await service.get(admin_id=admin_id, fix_id=fix_id)
    return success_response(data=result.get("data"))


@router.post("/fixes/{fix_id}/resolution", status_code=201)
async def act_on_fix_resolution(
    fix_id: uuid.UUID,
    response: Response,
    body: ResolutionBody = Body(...),
    admin_id: uuid.UUID = Depends(require_permission(_RESOLVE)),
    service: GmbFixResolutionAdminService = Depends(get_gmb_fix_resolution_admin_service),
) -> dict:
    result = await service.act(admin_id=admin_id, fix_id=fix_id, body=_wire(body))
    data = result.get("data") or {}
    if data.get("created") is False:
        response.status_code = 200
    return success_response(data=data, message="Manual resolution step recorded")
