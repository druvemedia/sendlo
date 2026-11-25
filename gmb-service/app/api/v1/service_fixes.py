"""GMB-AUTOFIX P3.5 HTTP API: services (`SERVICE_ITEMS`) fixes, owner-facing.

  GET  /gmb/locations/{location_id}/services-fix/options     Google's current services, fingerprint, categories,
                                                              eligible catalogue services, limits
  POST /gmb/actions/{action_id}/services-fixes                {base_fingerprint, catalogue[], custom[], fills[]}
                                                              (+ Idempotency-Key) -> 201 {fix, quota, created}
  POST /gmb/fixes/{fix_id}/approve-services                   {expected_version, approved_fingerprint,
                                                              proposal_hash, consent: true}

Reading, rejecting and cancelling a services fix use the existing `GET /gmb/fixes/...` and `POST .../reject |
/cancel` routes (kind-aware responses). The description-only routes (`PUT`, `/approve`, `/regenerate`, `/retry`)
refuse a services fix with 409 `FIX_KIND_MISMATCH`.

Ownership always comes from the token (user -> account -> location); a foreign id is a plain 404. All three routes
need `GMB_SERVICES_FIX_ENABLED` (409 `SERVICES_FIX_DISABLED` otherwise; `GMB_FIX_ENABLED` never enables them) and
refuse a restricted account (H1). They READ Google (services, profile, categories) and never write to it: approval
records the owner's consent only — no Google write, no executor, no worker, nothing scheduled.
"""

import uuid

from fastapi import APIRouter, Depends, Header, Response

from app.api.deps import get_services_fix_service, get_unrestricted_user_id
from app.api.v1.audit_fixes import fix_create_rate_limit, fix_update_rate_limit
from app.schemas.audit_fix import quota_dict
from app.schemas.service_fix import ServicesFixApproveRequest, ServicesFixCreateRequest, services_fix_dict
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("/gmb/locations/{location_id}/services-fix/options", dependencies=[Depends(fix_update_rate_limit)])
async def services_fix_options(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # reads Google on the owner's behalf (H1.3)
    service=Depends(get_services_fix_service),
) -> dict:
    return success_response(data=await service.options(user_id=user_id, location_id=location_id))


@router.post("/gmb/actions/{action_id}/services-fixes", status_code=201, dependencies=[Depends(fix_create_rate_limit)])
async def create_services_fix(
    action_id: uuid.UUID,
    body: ServicesFixCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=64),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service=Depends(get_services_fix_service),
) -> dict:
    replay = await service.is_replay(user_id=user_id, idempotency_key=idempotency_key)
    fix = await service.propose(user_id=user_id, action_id=action_id, selection=body.to_selection(),
                                idempotency_key=idempotency_key)
    if replay:
        response.status_code = 200
    return success_response(data={"fix": services_fix_dict(fix), "quota": quota_dict(await service.quota(fix.gmb_location_id)),
                                  "created": not replay})


@router.post("/gmb/fixes/{fix_id}/approve-services", dependencies=[Depends(fix_update_rate_limit)])
async def approve_services_fix(
    fix_id: uuid.UUID,
    body: ServicesFixApproveRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service=Depends(get_services_fix_service),
) -> dict:
    fix = await service.approve(user_id=user_id, fix_id=fix_id, expected_version=body.expected_version,
                                approved_fingerprint=body.approved_fingerprint,
                                approved_proposal_hash=body.proposal_hash, consent=body.consent)
    return success_response(data=services_fix_dict(fix),
                            message="Approved. Nothing has been sent to Google yet.")
