"""GMB-AUTOFIX-P2 HTTP API: business-description fixes (owner-facing).

  POST /gmb/actions/{action_id}/fixes          {source: AI|OWNER, text?} (+ Idempotency-Key) -> 201 {fix, quota}
  GET  /gmb/fixes/{fix_id}
  GET  /gmb/locations/{location_id}/fixes      history (?page= ?page_size=)
  GET  /gmb/locations/{location_id}/fix-quota  {used, limit, remaining, resets_at}
  PUT  /gmb/fixes/{fix_id}                     {text, expected_version}       owner edit (never counts as AI)
  POST /gmb/fixes/{fix_id}/regenerate          new AI proposal (counts)
  POST /gmb/fixes/{fix_id}/approve             {expected_version, approved_value_hash, consent: true}
  POST /gmb/fixes/{fix_id}/reject | /cancel | /retry   {expected_version?}

Ownership always comes from the token (user -> account -> location); a foreign id is a plain 404. Writes need
GMB_FIX_ENABLED (409 FIX_DISABLED otherwise); reads, reject and cancel always work. Only the fix worker writes
to Google; these endpoints at most READ the current profile when a proposal is created.
"""

import uuid

from fastapi import APIRouter, Depends, Header, Query, Response

from app.api.deps import get_current_user_id, get_fix_service, get_unrestricted_user_id
from app.core.redis import redis_client
from app.schemas.audit_fix import (
    FixApproveRequest,
    FixCreateRequest,
    FixEditRequest,
    FixVersionRequest,
    fix_dict,
    quota_dict,
)
from app.services.fix.service import GmbAuditFixService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()

fix_create_rate_limit = build_rate_limit_dependency(redis_client, limit=10, window_seconds=60, scope="gmb-fix-create")
fix_update_rate_limit = build_rate_limit_dependency(redis_client, limit=60, window_seconds=60, scope="gmb-fix-update")


@router.post("/gmb/actions/{action_id}/fixes", status_code=201, dependencies=[Depends(fix_create_rate_limit)])
async def create_fix(
    action_id: uuid.UUID,
    body: FixCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=64),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    fix, created = await service.create(user_id=user_id, action_id=action_id, source=body.source, text=body.text,
                                        idempotency_key=idempotency_key)
    if not created:
        response.status_code = 200
    return success_response(data={"fix": fix_dict(fix), "quota": quota_dict(await service.quota(fix.gmb_location_id)),
                                  "created": created})


@router.get("/gmb/fixes/{fix_id}")
async def get_fix(
    fix_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    return success_response(data=fix_dict(await service.get(user_id=user_id, fix_id=fix_id)))


@router.get("/gmb/locations/{location_id}/fixes")
async def list_fixes(
    location_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    rows, total, _ = await service.history(user_id=user_id, location_id=location_id, offset=(page - 1) * page_size,
                                           limit=page_size)
    return success_response(data=[fix_dict(f) for f in rows],
                            metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/gmb/locations/{location_id}/fix-quota")
async def fix_quota(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    _, _, quota = await service.history(user_id=user_id, location_id=location_id, offset=0, limit=1)
    return success_response(data=quota_dict(quota))


@router.put("/gmb/fixes/{fix_id}", dependencies=[Depends(fix_update_rate_limit)])
async def edit_fix(
    fix_id: uuid.UUID,
    body: FixEditRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    fix = await service.edit(user_id=user_id, fix_id=fix_id, text=body.text, expected_version=body.expected_version)
    return success_response(data=fix_dict(fix))


@router.post("/gmb/fixes/{fix_id}/regenerate", status_code=201, dependencies=[Depends(fix_create_rate_limit)])
async def regenerate_fix(
    fix_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    fix = await service.regenerate(user_id=user_id, fix_id=fix_id)
    return success_response(data={"fix": fix_dict(fix), "quota": quota_dict(await service.quota(fix.gmb_location_id))})


@router.post("/gmb/fixes/{fix_id}/approve", dependencies=[Depends(fix_update_rate_limit)])
async def approve_fix(
    fix_id: uuid.UUID,
    body: FixApproveRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    fix = await service.approve(user_id=user_id, fix_id=fix_id, expected_version=body.expected_version,
                                approved_value_hash=body.approved_value_hash, consent=body.consent)
    return success_response(data=fix_dict(fix))


@router.post("/gmb/fixes/{fix_id}/reject", dependencies=[Depends(fix_update_rate_limit)])
async def reject_fix(
    fix_id: uuid.UUID,
    body: FixVersionRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    return success_response(data=fix_dict(await service.reject(user_id=user_id, fix_id=fix_id,
                                                               expected_version=body.expected_version)))


@router.post("/gmb/fixes/{fix_id}/cancel", dependencies=[Depends(fix_update_rate_limit)])
async def cancel_fix(
    fix_id: uuid.UUID,
    body: FixVersionRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    return success_response(data=fix_dict(await service.cancel(user_id=user_id, fix_id=fix_id,
                                                               expected_version=body.expected_version)))


@router.post("/gmb/fixes/{fix_id}/retry", dependencies=[Depends(fix_update_rate_limit)])
async def retry_fix(
    fix_id: uuid.UUID,
    body: FixVersionRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbAuditFixService = Depends(get_fix_service),
) -> dict:
    return success_response(data=fix_dict(await service.retry(user_id=user_id, fix_id=fix_id,
                                                              expected_version=body.expected_version)))
