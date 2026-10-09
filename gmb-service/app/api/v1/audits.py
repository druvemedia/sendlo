"""GMB-AUDIT-1: Google Business Profile deep audit routes.

  POST /gmb/audits                        queue an audit for a connected location (202)
  GET  /gmb/audits/{audit_id}             status for polling + result + analysis
  GET  /gmb/audits/{audit_id}/findings    findings (optional ?domain= / ?outcome=)

The API never calls Google — the `gmb-audit-worker` runs the audit. Ownership
resolves through user -> account -> location (404 otherwise). A POST while an
audit is already running for the location returns that audit (no duplicate run).
"""

import uuid

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import get_audit_service, get_current_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.audit import AuditCreateRequest, audit_dict, findings_list
from app.services.gmb_audit_service import GmbAuditService
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response

router = APIRouter()
settings = get_settings()

audit_create_rate_limit = build_rate_limit_dependency(
    redis_client, limit=settings.gmb_audit_create_rate_limit_per_minute, window_seconds=60, scope="gmb-audit-create"
)


@router.post("/gmb/audits", status_code=202, dependencies=[Depends(audit_create_rate_limit)])
async def create_audit(
    body: AuditCreateRequest,
    response: Response,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditService = Depends(get_audit_service),
) -> dict:
    audit, created = await service.create(user_id=user_id, location_id=body.location_id)
    response.status_code = 202
    return success_response(
        message="Audit queued" if created else "An audit for this location is already running",
        data={**audit_dict(audit), "created": created},
    )


@router.get("/gmb/audits/{audit_id}")
async def get_audit(
    audit_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditService = Depends(get_audit_service),
) -> dict:
    audit = await service.get(user_id=user_id, audit_id=audit_id)
    return success_response(data=audit_dict(audit))


@router.get("/gmb/audits/{audit_id}/findings")
async def get_audit_findings(
    audit_id: uuid.UUID,
    domain: str | None = Query(default=None, max_length=32),
    outcome: str | None = Query(default=None, max_length=16),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditService = Depends(get_audit_service),
) -> dict:
    audit = await service.get(user_id=user_id, audit_id=audit_id)
    items = findings_list(audit, domain=domain, outcome=outcome)
    return success_response(data={"audit_id": str(audit.id), "status": audit.status, "findings": items, "count": len(items)})
