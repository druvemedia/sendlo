"""`/api/v1/admin/deletion-requests/*` — Super Admin review of user account
deletion requests (Sendlo V1.1.1; docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md
§5.1, §5.3).

- List / detail: `users.read` (visibility is not itself dangerous — same
  rule as `GET /admin/operations/{id}`).
- Approve / reject: `users.deletion_requests.review`, granted to zero roles
  explicitly, so SUPER_ADMIN only (`f8c2d6a1b4e9`).

"Temporarily disable account" is deliberately NOT a deletion-request
action: it is the existing `PATCH /admin/users/{id}/status` (users.suspend),
which leaves the request, its 7-day window and its 14-day deadline untouched
(final audit §4.3).
"""

import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import get_deletion_request_admin_service, require_permission
from app.core.config import get_settings
from app.services.deletion_request_admin_service import DeletionRequestAdminService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/deletion-requests")
settings = get_settings()

_REVIEW_PERMISSION = "users.deletion_requests.review"


class RejectDeletionRequestBody(BaseModel):
    reason_code: str = Field(min_length=1, max_length=50)
    note: str | None = Field(default=None, max_length=2000)


@router.get("")
async def list_deletion_requests(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    status: str | None = Query(default=None),
    user_id: uuid.UUID | None = Query(default=None, description="Filter to one user's requests (V1.1.4)"),
    admin_id=Depends(require_permission("users.read")),
    service: DeletionRequestAdminService = Depends(get_deletion_request_admin_service),
) -> dict:
    result = await service.list_requests(
        admin_id=admin_id, page=page, page_size=page_size, status=status, user_id=str(user_id) if user_id else None
    )
    metadata = result.get("metadata")
    return success_response(data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None)


@router.get("/health")
async def deletion_pipeline_health(
    admin_id=Depends(require_permission("users.read")),
    service: DeletionRequestAdminService = Depends(get_deletion_request_admin_service),
) -> dict:
    """Sendlo V1.1.2 operational health: worker liveness (DB heartbeat),
    request/operation/step counts and alert codes. No user data. Declared
    before `/{request_id}` so "health" is never treated as a request id."""
    return success_response(data=await service.health(admin_id=admin_id))


@router.get("/{request_id}")
async def get_deletion_request(
    request_id: str,
    admin_id=Depends(require_permission("users.read")),
    service: DeletionRequestAdminService = Depends(get_deletion_request_admin_service),
) -> dict:
    result = await service.get_request(admin_id=admin_id, request_id=request_id)
    return success_response(data=result.get("data"))


@router.post("/{request_id}/approve")
async def approve_deletion_request(
    request_id: str,
    admin_id=Depends(require_permission(_REVIEW_PERMISSION)),
    service: DeletionRequestAdminService = Depends(get_deletion_request_admin_service),
) -> dict:
    """A decision only. Deletion cannot start before the request's
    `cancel_until`, and the user can still cancel until then."""
    result = await service.approve(admin_id=admin_id, request_id=request_id)
    return success_response(data=result.get("data"), message="Deletion request approved")


@router.post("/{request_id}/reject")
async def reject_deletion_request(
    request_id: str,
    payload: RejectDeletionRequestBody,
    admin_id=Depends(require_permission(_REVIEW_PERMISSION)),
    service: DeletionRequestAdminService = Depends(get_deletion_request_admin_service),
) -> dict:
    """Only the predefined legal/security reason codes are accepted
    (validated by auth-service; anything else is 422)."""
    result = await service.reject(
        admin_id=admin_id, request_id=request_id, reason_code=payload.reason_code, note=payload.note
    )
    return success_response(data=result.get("data"), message="Deletion request rejected")
