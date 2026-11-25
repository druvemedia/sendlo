"""`/api/v1/internal/users` — admin-scoped user read/lifecycle management.

Consumed exclusively by admin-service (Admin Panel Phase 0 audit, Section
Q's MVP; lifecycle routes added by the Admin Control Plane project).
Authenticated with `get_admin_service_caller` (the shared
`ADMIN_SERVICE_CREDENTIAL`), NOT the creator JWT dependency every other
route in this service uses — a creator's access token is not accepted
here, and this service credential is not accepted on any creator-facing
route. Not registered in `infra/nginx/conf.d/sendlo.conf`'s public
ingress — reachable only from inside the Docker network, same trust
boundary as `analytics-service`'s `/platform-analytics/*`, with this
service-credential check as the second, independent layer (see
`sendlo_shared.security.service_credential`'s docstring for why network
position alone was rejected for this).

Lifecycle routes (`PATCH .../status`, `DELETE`, `POST .../restore`,
`PATCH` profile) return the mutated user; per the approved plan, auth-service
does not maintain its own administrative audit trail for these — admin-service
records the action in its own `admin_audit_log`, using the response returned
here as the "after" state.
"""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller, get_admin_user_service, get_service_caller
from app.db.session import get_db
from app.models.enums import IdentityProvider
from app.repositories.user_identity_repository import UserIdentityRepository
from app.repositories.user_repository import UserRepository
from app.schemas.auth import (
    AdminDeleteUserRequest,
    AdminSetUserStatusRequest,
    AdminUpdateUserRequest,
    UserResponse,
)
from app.services.admin_user_service import AdminUserService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


async def _user_views(db: AsyncSession, users) -> list[dict]:
    """`UserResponse`s with `apple_linked` resolved in one batch query."""
    apple_ids = await UserIdentityRepository(db).user_ids_with_provider(
        IdentityProvider.APPLE, [user.id for user in users]
    )
    return [
        UserResponse.from_user(user, apple_linked=user.id in apple_ids).model_dump(mode="json") for user in users
    ]


async def _user_view(db: AsyncSession, user) -> dict:
    return (await _user_views(db, [user]))[0]


@router.get("/users/{user_id}/contact-info")
async def get_user_contact_info(
    user_id: uuid.UUID,
    _caller: None = Depends(get_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Notification Platform project, Gate 2: the minimal peer-service
    lookup notification-service needs to actually dispatch an email/SMS —
    email + phone only, never name/password/verification state/anything
    else `UserResponse` exposes. Gated by `get_service_caller` (plain
    internal-credential check, no acting-admin concept), NOT
    `get_admin_service_caller` — this isn't an admin action, see that
    dependency's docstring."""
    user = await UserRepository(db).get_by_id(user_id, include_deleted=True)
    if user is None:
        raise NotFoundException("User not found")
    return success_response(data={"email": user.email, "phone": user.phone})


@router.get("/users")
async def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    search: str | None = Query(default=None),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await UserRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, search=search
    )
    data = await _user_views(db, items)
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/users/{user_id}")
async def get_user(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await UserRepository(db).get_by_id(user_id, include_deleted=True)
    if user is None:
        raise NotFoundException("User not found")
    return success_response(data=await _user_view(db, user))


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: uuid.UUID,
    payload: AdminUpdateUserRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    user = await service.update_profile(user_id=user_id, name=payload.name, phone=payload.phone)
    apple_linked = await service.is_apple_linked(user.id)
    data = UserResponse.from_user(user, apple_linked=apple_linked).model_dump(mode="json")
    return success_response(data=data, message="User updated")


@router.patch("/users/{user_id}/status")
async def admin_set_user_status(
    user_id: uuid.UUID,
    payload: AdminSetUserStatusRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    user = await service.set_active(user_id=user_id, is_active=payload.is_active, reason=payload.reason)
    message = "User activated" if payload.is_active else "User suspended"
    apple_linked = await service.is_apple_linked(user.id)
    data = UserResponse.from_user(user, apple_linked=apple_linked).model_dump(mode="json")
    return success_response(data=data, message=message)


@router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: uuid.UUID,
    payload: AdminDeleteUserRequest,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    user = await service.soft_delete(user_id=user_id, reason=payload.reason)
    apple_linked = await service.is_apple_linked(user.id)
    data = UserResponse.from_user(user, apple_linked=apple_linked).model_dump(mode="json")
    return success_response(data=data, message="User deleted")


@router.post("/users/{user_id}/restore")
async def admin_restore_user(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    user = await service.restore(user_id=user_id)
    apple_linked = await service.is_apple_linked(user.id)
    data = UserResponse.from_user(user, apple_linked=apple_linked).model_dump(mode="json")
    return success_response(data=data, message="User restored")


@router.post("/users/{user_id}/deletion-lock")
async def admin_lock_user_for_deletion(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    """H1.1b: first step of admin-service's manual hard-delete saga — lock
    the account (self-service restriction + all sessions revoked) before any
    cleanup. Idempotent; deletes nothing. 409 while the user has an open
    self-service deletion request."""
    return success_response(data=await service.lock_for_deletion(user_id=user_id), message="Account locked for deletion")


@router.delete("/users/{user_id}/avatar-objects")
async def admin_purge_user_avatar_objects(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    """Sendlo V1.1.3: saga step `auth-service:avatar-object` — strict,
    idempotent deletion of every avatar object under `{user_id}/`. 409 while
    the user's deletion request is still PENDING/APPROVED."""
    return success_response(data=await service.purge_avatar_objects(user_id=user_id), message="Avatar objects deleted")


@router.delete("/users/{user_id}/purge")
async def admin_purge_user(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminUserService = Depends(get_admin_user_service),
) -> dict:
    """Super Admin Control Plane project — physical row deletion, distinct
    from `DELETE /users/{user_id}` above (soft-delete). One step of
    admin-service's cross-service deletion saga
    (Part C1/H5 of the plan) — never called directly by a human, only by
    admin-service's saga orchestrator, which is why this has no
    reason/confirmation parameter of its own: that confirmation already
    happened once, at the saga's entry point in admin-service."""
    await service.hard_delete(user_id=user_id)
    return success_response(data={"purged": True}, message="User permanently deleted")
