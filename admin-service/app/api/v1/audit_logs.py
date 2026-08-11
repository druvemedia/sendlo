"""`/api/v1/admin/audit-logs` — read-only view of admin-service's own audit
trail (`admin.admin_audit_log`). Does not surface any owning service's own
audit log (e.g. `payment.audit_log`) — those stay queried directly by
whoever operates that service, out of scope for the Admin MVP."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.core.config import get_settings
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/audit-logs")
settings = get_settings()


@router.get("")
async def list_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    _admin_id=Depends(require_permission("audit_logs.read")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await AuditLogRepository(db).list_page(offset=(page - 1) * page_size, limit=page_size)
    data = [
        {
            "id": str(item.id),
            "admin_user_id": str(item.admin_user_id) if item.admin_user_id else None,
            "action": item.action,
            "target_type": item.target_type,
            "target_id": item.target_id,
            "payload": item.payload,
            "created_at": item.created_at.isoformat(),
        }
        for item in items
    ]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))
