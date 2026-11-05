"""`/api/v1/internal/deletion-requests*` — Super Admin review of account
deletion requests (Sendlo V1.1.1), consumed only by admin-service.

Same trust boundary as `internal_users.py`: `get_admin_service_caller`
(shared `ADMIN_SERVICE_CREDENTIAL` + forwarded admin identity), no creator
JWT, not exposed by nginx. The SUPER_ADMIN-only rule for approve/reject is
enforced in admin-service (`users.deletion_requests.review`, zero explicit
role grants); this service records the forwarded admin id on the request
and in its event log.

Deliberately NOT gated by `ACCOUNT_DELETION_ENABLED`: a request created
while the flag was on must still be reviewable and reach a final outcome.

Worker-facing routes (V1.1.2): stats, auto-approval sweep, APPROVED →
DELETING sweep, and DELETING → COMPLETED.
"""

import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import get_account_deletion_service, get_admin_service_caller, get_deletion_notification_service
from app.schemas.account_deletion import AdminDeletionRequestView, AdminRejectDeletionRequest
from app.services.account_deletion_service import AccountDeletionService
from app.services.deletion_notification_service import DeletionNotificationService
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


def _view(snapshot) -> dict:
    return AdminDeletionRequestView.from_snapshot(snapshot).model_dump(mode="json")


@router.get("/deletion-requests")
async def list_deletion_requests(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    user_id: uuid.UUID | None = Query(default=None),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    items, total = await service.list_page(page=page, page_size=page_size, status=status, user_id=user_id)
    return success_response(
        data=[_view(item) for item in items],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


# ------------------------------------------------------------------
# Worker-facing (V1.1.2) — called only by admin-service's
# account-deletion-worker (system actor). Declared before
# `/deletion-requests/{request_id}` so "stats" is not parsed as an id.
# Every transition below is DB-clock-conditioned and SKIP LOCKED-safe in
# the repository; calling them repeatedly or concurrently is safe.
# ------------------------------------------------------------------
@router.get("/deletion-requests/stats")
async def deletion_request_stats(
    start_grace_seconds: int = Query(default=3600, ge=0, le=7 * 24 * 3600),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """PII-free counts for monitoring (no ids, no user data)."""
    stats = await service.stats(start_grace_seconds=start_grace_seconds)
    return success_response(data={**stats, "server_time": stats["server_time"].isoformat()})


@router.post("/deletion-requests/auto-approve-due")
async def auto_approve_due_deletion_requests(
    limit: int = Query(default=100, ge=1, le=500),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """PENDING → APPROVED (system) at the 14-day deadline. A decision only."""
    approved = await service.auto_approve_due(limit=limit)
    return success_response(data={"approved_ids": [str(r.id) for r in approved]})


@router.post("/deletion-requests/start-due")
async def start_due_deletion_requests(
    limit: int = Query(default=100, ge=1, le=500),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """APPROVED → DELETING once `now() >= cancel_until` — the point of no
    return. Commits before the worker runs any cleanup step."""
    started = await service.start_due(limit=limit)
    return success_response(
        data={"started": [{"id": str(r.id), "user_id": str(r.user_id) if r.user_id else None} for r in started]}
    )


@router.post("/deletion-requests/notifications/dispatch")
async def dispatch_deletion_notifications(
    limit: int = Query(default=50, ge=1, le=200),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: DeletionNotificationService = Depends(get_deletion_notification_service),
) -> dict:
    """V1.1.4: deliver due notifications (claim + lease + retry). Counts only."""
    return success_response(data=await service.dispatch_due(limit=limit))


class _ProgressBody(BaseModel):
    model_config = {"extra": "forbid"}

    categories: list[dict] = Field(max_length=50)


@router.put("/deletion-requests/{request_id}/progress")
async def put_deletion_progress(
    request_id: uuid.UUID,
    payload: _ProgressBody,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """V1.1.4: the worker's PII-free per-category cleanup summary (codes and
    states validated; 409 unless the request is DELETING/COMPLETED)."""
    await service.set_progress(request_id=request_id, categories=payload.categories)
    return success_response(data={"id": str(request_id)}, message="Progress recorded")


@router.post("/deletion-requests/{request_id}/complete")
async def complete_deletion_request(
    request_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """DELETING → COMPLETED; 409 with the current status otherwise."""
    request = await service.complete(request_id=request_id)
    return success_response(data={"id": str(request.id), "status": request.status}, message="Deletion completed")


@router.get("/deletion-requests/{request_id}")
async def get_deletion_request(
    request_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    return success_response(data=_view(await service.get(request_id)))


@router.post("/deletion-requests/{request_id}/approve")
async def approve_deletion_request(
    request_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """A decision only — deletion cannot start before `cancel_until`, and
    the user can still cancel until then (final audit §4.8)."""
    snapshot = await service.approve(request_id=request_id, admin_id=caller.admin_user_id)
    return success_response(data=_view(snapshot), message="Deletion request approved")


@router.post("/deletion-requests/{request_id}/reject")
async def reject_deletion_request(
    request_id: uuid.UUID,
    payload: AdminRejectDeletionRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    snapshot = await service.reject(
        request_id=request_id, admin_id=caller.admin_user_id, reason_code=payload.reason_code, note=payload.note
    )
    return success_response(data=_view(snapshot), message="Deletion request rejected")


@router.get("/users/{user_id}/deletion-request")
async def get_open_deletion_request_for_user(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AccountDeletionService = Depends(get_account_deletion_service),
) -> dict:
    """The user's OPEN request (PENDING / APPROVED / DELETING) or `null` —
    used by admin-service's permanent-delete guard."""
    snapshot = await service.get_open_for_user(user_id)
    return success_response(data=_view(snapshot) if snapshot else None)
