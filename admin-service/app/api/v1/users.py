"""`/api/v1/admin/users/*` — proxies to auth-service's
`/api/v1/internal/users` (see `auth-service/app/api/v1/internal_users.py`)
for identity/lifecycle, and to payment-service's user-keyed entitlement
overrides for `.../entitlement-overrides` (see
`payment-service/app/api/v1/internal_subscription_overrides.py`).

Reads (`users.read`) stay unaudited, matching every other read-only route
in this service. Every mutation goes through `UserAdminService`/
`EntitlementOverrideAdminService`, which record admin-service's own audit
entry on both success and failure — see those services' own docstrings.
"""

import uuid

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import (
    get_auth_service_client,
    get_entitlement_override_admin_service,
    get_user_admin_service,
    get_user_deletion_service,
    require_permission,
)
from app.clients.auth_service_client import AuthServiceClient
from app.core.config import get_settings
from app.schemas.deletion_operation import (
    DeletionOperationResponse,
    DeletionOperationStepResponse,
    HardDeleteUserRequest,
)
from app.schemas.entitlement_override import EntitlementOverrideRequest
from app.schemas.user_admin import UserDeleteRequest, UserSetStatusRequest, UserUpdateRequest
from app.services.entitlement_override_admin_service import EntitlementOverrideAdminService
from app.services.user_admin_service import UserAdminService
from app.services.user_deletion_service import UserDeletionService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/users")
settings = get_settings()

_PERMISSION = "users.read"


@router.get("")
async def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    search: str | None = Query(default=None),
    admin_id=Depends(require_permission(_PERMISSION)),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> dict:
    result = await client.list_users(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, search=search
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/{user_id}")
async def get_user(
    user_id: str,
    admin_id=Depends(require_permission(_PERMISSION)),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> dict:
    result = await client.get_user(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id)
    return success_response(data=result.get("data"))


@router.patch("/{user_id}")
async def update_user(
    user_id: str,
    payload: UserUpdateRequest,
    admin_id=Depends(require_permission("users.update")),
    service: UserAdminService = Depends(get_user_admin_service),
) -> dict:
    result = await service.update_user(admin_id=admin_id, user_id=user_id, name=payload.name, phone=payload.phone)
    return success_response(data=result.get("data"), message="User updated")


@router.patch("/{user_id}/status")
async def set_user_status(
    user_id: str,
    payload: UserSetStatusRequest,
    # A single permission gates both directions of the toggle — mirrors
    # `AdminManagementService.set_active` (admin-service's own admin users)
    # and auth-service's own `AdminUserService.set_active`, both of which
    # use one permission/route for suspend+activate rather than two.
    admin_id=Depends(require_permission("users.suspend")),
    service: UserAdminService = Depends(get_user_admin_service),
) -> dict:
    result = await service.set_user_status(
        admin_id=admin_id, user_id=user_id, is_active=payload.is_active, reason=payload.reason
    )
    message = "User activated" if payload.is_active else "User suspended"
    return success_response(data=result.get("data"), message=message)


@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    payload: UserDeleteRequest,
    # `users.delete` — granted only to SUPER_ADMIN (implicit) and ADMIN
    # per the migrated permission catalog; SUPPORT/OPERATIONS explicitly
    # do not hold it (see the Gate 4 migration's role-grant table).
    admin_id=Depends(require_permission("users.delete")),
    service: UserAdminService = Depends(get_user_admin_service),
) -> dict:
    result = await service.delete_user(admin_id=admin_id, user_id=user_id, reason=payload.reason)
    return success_response(data=result.get("data"), message="User deleted")


@router.post("/{user_id}/restore")
async def restore_user(
    user_id: str,
    admin_id=Depends(require_permission("users.restore")),
    service: UserAdminService = Depends(get_user_admin_service),
) -> dict:
    result = await service.restore_user(admin_id=admin_id, user_id=user_id)
    return success_response(data=result.get("data"), message="User restored")


@router.post("/{user_id}/hard-delete", status_code=202)
async def hard_delete_user(
    user_id: str,
    payload: HardDeleteUserRequest,
    response: Response,
    # `users.hard_delete` — SUPER_ADMIN only (zero explicit role grants,
    # see the `d3b7f92c460a` migration). Deliberately separate from
    # `users.delete` (soft-delete, ADMIN-held) — this is irreversible and
    # cross-service.
    admin_id=Depends(require_permission("users.hard_delete")),
    service: UserDeletionService = Depends(get_user_deletion_service),
) -> dict:
    """Kicks off the cross-service hard-delete saga (Part C1/H5 of the
    plan) and returns immediately once every step has been attempted —
    `202 Accepted`, never a bare `200`, because this is NOT a single
    atomic operation: `status` may be `PARTIALLY_FAILED` if any owning
    service's purge step failed, in which case `POST
    /admin/operations/{operation_id}/retry` retries just that step.
    Records are retained/anonymized per service according to the approved
    plan (financial records in payment-service are never deleted) — this
    is a real, audited, irreversible action, gated accordingly."""
    # Sendlo V1.1: refuse (409, audited) while the user has an open account
    # deletion request — checked before any purge call is made.
    await service.ensure_no_open_deletion_request(user_id=uuid.UUID(user_id), admin_id=admin_id)
    operation = await service.start(user_id=uuid.UUID(user_id), admin_id=admin_id, reason=payload.reason)
    _, steps = await service.get_operation(operation.id)
    response.headers["Location"] = f"/api/v1/admin/operations/{operation.id}"
    data = DeletionOperationResponse(
        id=operation.id,
        type=operation.type,
        target_id=operation.target_id,
        status=operation.status,
        reason=operation.reason,
        started_at=operation.started_at,
        completed_at=operation.completed_at,
        steps=[DeletionOperationStepResponse.model_validate(s) for s in steps],
    ).model_dump(mode="json")
    return success_response(data=data, message="User hard-delete operation started")


# ------------------------------------------------------------------
# User-keyed entitlement overrides (Admin Control Plane project) — the
# PRIMARY override contract (see `EntitlementOverrideAdminService`'s own
# docstring). Works for a free-tier user with zero subscriptions; no
# subscription prerequisite is added here or anywhere in this call chain.
# ------------------------------------------------------------------
@router.get("/{user_id}/entitlement-overrides")
async def get_user_entitlement_override(
    user_id: str,
    admin_id=Depends(require_permission("subscriptions.read")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.get_override_for_user(admin_id=admin_id, user_id=user_id)
    return success_response(data=result.get("data"))


@router.put("/{user_id}/entitlement-overrides")
async def set_user_entitlement_override(
    user_id: str,
    payload: EntitlementOverrideRequest,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.set_override_for_user(admin_id=admin_id, user_id=user_id, override=payload.model_dump())
    return success_response(data=result.get("data"), message="Entitlement override set")


@router.delete("/{user_id}/entitlement-overrides")
async def delete_user_entitlement_override(
    user_id: str,
    admin_id=Depends(require_permission("subscriptions.write")),
    service: EntitlementOverrideAdminService = Depends(get_entitlement_override_admin_service),
) -> dict:
    result = await service.delete_override_for_user(admin_id=admin_id, user_id=user_id)
    return success_response(data=result.get("data"), message="Entitlement override removed")
