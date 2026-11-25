"""GMB-AUDIT-1: Google Business Profile deep audit routes.

  POST /gmb/audits                        queue an audit for a connected location (202)
  GET  /gmb/audits/{audit_id}             status for polling + result + analysis
  GET  /gmb/audits/{audit_id}/findings    findings (optional ?domain= / ?outcome=)
  GET  /gmb/audits                        GMB-AUDIT-4 history (?location_id= ?status= ?page= ?page_size=)
  GET  /gmb/audits/{audit_id}/report.pdf  GMB-AUDIT-4 PDF of the STORED result (no Google/AI calls)

The API never calls Google — the `gmb-audit-worker` runs the audit. Ownership
resolves through user -> account -> location (404 otherwise). A POST while an
audit is already running for the location returns that audit (no duplicate run).
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Response
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_audit_service, get_current_user_id, get_unrestricted_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.audit import HISTORY_STATUSES, AuditCreateRequest, history_location_name, audit_dict, audit_history_item, findings_list
from app.services.audit.pdf_report import build_audit_pdf
from app.services.audit.report import build_report_content
from app.services.gmb_audit_service import GmbAuditService
from sendlo_shared.exceptions import AppException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()
settings = get_settings()
logger = get_logger("gmb-service.audit_report")


class ReportGenerationError(AppException):
    status_code = 500
    error_code = "REPORT_GENERATION_FAILED"

audit_create_rate_limit = build_rate_limit_dependency(
    redis_client, limit=settings.gmb_audit_create_rate_limit_per_minute, window_seconds=60, scope="gmb-audit-create"
)


# GMB-AUDIT-4: PDF rendering is CPU work on the API process — bounded per client like other heavy reads.
audit_report_rate_limit = build_rate_limit_dependency(
    redis_client, limit=20, window_seconds=60, scope="gmb-audit-report"
)


@router.get("/gmb/audits")
async def list_audits(
    location_id: uuid.UUID | None = Query(default=None),
    status: str | None = Query(default=None, max_length=16),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditService = Depends(get_audit_service),
) -> dict:
    """The caller's audit history, newest first. Ownership comes from the token only; a `location_id` the
    caller does not own simply matches nothing (no existence signal)."""
    if status is not None and status not in HISTORY_STATUSES:
        raise ValidationException("Unknown audit status filter", errors=[{"field": "status", "code": "INVALID_STATUS"}])
    rows, total = await service.history(user_id=user_id, location_id=location_id,
                                        statuses=(status,) if status else None,
                                        offset=(page - 1) * page_size, limit=page_size)
    return success_response(
        data=[audit_history_item(audit, location) for audit, location in rows],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/gmb/audits/{audit_id}/report.pdf", dependencies=[Depends(audit_report_rate_limit)])
async def download_audit_report(
    audit_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbAuditService = Depends(get_audit_service),
) -> Response:
    """PDF of the stored audit (404 unknown / another user's; 409 still running or no result). Built per
    request and never stored, so no copy outlives the audit's own retention."""
    audit, location = await service.get_for_report(user_id=user_id, audit_id=audit_id)
    content = build_report_content(audit, audit_data=audit_dict(audit), findings=findings_list(audit),
                                   location_name=history_location_name(audit, location, datetime.now(timezone.utc)))
    try:
        pdf = await run_in_threadpool(build_audit_pdf, content)
    except Exception as exc:  # noqa: BLE001 - a rendering failure is a clean 500, never a stack trace
        logger.error("gmb_audit.report_failed", extra={"error_type": type(exc).__name__})
        raise ReportGenerationError("The report could not be generated. Please try again.") from exc
    stamp = audit.completed_at or audit.created_at  # timestamptz; the file is named by its UTC date, like the PDF
    day = (stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)).strftime("%Y-%m-%d")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="sendlo-gmb-audit-{day}.pdf"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/gmb/audits", status_code=202, dependencies=[Depends(audit_create_rate_limit)])
async def create_audit(
    body: AuditCreateRequest,
    response: Response,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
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
