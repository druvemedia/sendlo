"""`/api/v1/admin/operations/*` — status and retry for admin-service's
cross-service deletion sagas (Super Admin Control Plane project, Part
C1/H5). Currently backs `POST /admin/users/{id}/hard-delete`; the same
`DeletionOperation`/`DeletionOperationStep` tables are designed to carry a
future `SUBSCRIPTION_HARD_DELETE` type without a schema change.

`GET` is gated by `users.read` (visibility into an in-flight/completed
operation is not itself dangerous); `retry` is gated by the same
`users.hard_delete` permission that started the operation, since retrying
a step re-attempts the same irreversible action.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_user_deletion_service, require_permission
from app.schemas.deletion_operation import DeletionOperationResponse, DeletionOperationStepResponse, RetryStepRequest
from app.services.user_deletion_service import UserDeletionService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/operations")


def _to_response(operation, steps) -> dict:
    return DeletionOperationResponse(
        id=operation.id,
        type=operation.type,
        target_id=operation.target_id,
        status=operation.status,
        reason=operation.reason,
        started_at=operation.started_at,
        completed_at=operation.completed_at,
        steps=[DeletionOperationStepResponse.model_validate(s) for s in steps],
        deletion_request_id=operation.deletion_request_id,
        request_completed_at=operation.request_completed_at,
    ).model_dump(mode="json")


@router.get("/{operation_id}")
async def get_operation(
    operation_id: uuid.UUID,
    admin_id=Depends(require_permission("users.read")),
    service: UserDeletionService = Depends(get_user_deletion_service),
) -> dict:
    operation, steps = await service.get_operation(operation_id)
    return success_response(data=_to_response(operation, steps))


@router.post("/{operation_id}/retry")
async def retry_operation_step(
    operation_id: uuid.UUID,
    payload: RetryStepRequest,
    admin_id=Depends(require_permission("users.hard_delete")),
    service: UserDeletionService = Depends(get_user_deletion_service),
) -> dict:
    await service.retry_step(operation_id=operation_id, service=payload.service, admin_id=admin_id)
    operation, steps = await service.get_operation(operation_id)
    return success_response(data=_to_response(operation, steps), message=f"Retried {payload.service} step")
