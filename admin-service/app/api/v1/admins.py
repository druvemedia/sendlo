"""`/api/v1/admin/admins/*` — managing admin users and their role
assignments. Two permissions, deliberately separate (Admin Panel Phase 0
audit, Section 11): `admins.manage` for creating/disabling admin accounts,
`roles.manage` for assigning/revoking which roles an admin holds — someone
trusted to create support staff isn't automatically trusted to grant
SUPER_ADMIN.
"""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_password_reset_service, require_permission
from app.core.config import get_settings
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from app.schemas.admin_auth import AdminUserResponse
from app.schemas.admin_management import CreateAdminRequest, RoleAssignmentRequest, SetActiveRequest
from app.services.admin_management_service import AdminManagementService
from app.services.password_reset_service import PasswordResetService
from app.services.rbac_service import RbacService
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/admins")
settings = get_settings()


def _get_service(db: AsyncSession = Depends(get_db)) -> AdminManagementService:
    from app.repositories.audit_log_repository import AuditLogRepository

    return AdminManagementService(
        admin_user_repo=AdminUserRepository(db), rbac_repo=RbacRepository(db), audit_log_repo=AuditLogRepository(db)
    )


async def _to_response(admin_user, db: AsyncSession) -> AdminUserResponse:
    roles = await RbacService(RbacRepository(db)).get_role_names(admin_user.id)
    return AdminUserResponse(
        id=str(admin_user.id), email=admin_user.email, name=admin_user.name,
        is_active=admin_user.is_active, password_reset_required=admin_user.password_reset_required, roles=roles,
    )


@router.get("")
async def list_admins(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    _admin_id=Depends(require_permission("admins.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await AdminUserRepository(db).list_page(offset=(page - 1) * page_size, limit=page_size)
    data = [(await _to_response(item, db)).model_dump() for item in items]
    return success_response(
        data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total)
    )


@router.post("")
async def create_admin(
    payload: CreateAdminRequest,
    admin_id=Depends(require_permission("admins.manage")),
    db: AsyncSession = Depends(get_db),
    service: AdminManagementService = Depends(_get_service),
) -> dict:
    admin_user = await service.create_admin(
        acting_admin_id=admin_id, email=payload.email, name=payload.name, password=payload.password
    )
    return success_response(data=(await _to_response(admin_user, db)).model_dump(), message="Admin created")


@router.patch("/{target_admin_id}/active")
async def set_active(
    target_admin_id: uuid.UUID,
    payload: SetActiveRequest,
    admin_id=Depends(require_permission("admins.manage")),
    db: AsyncSession = Depends(get_db),
    service: AdminManagementService = Depends(_get_service),
) -> dict:
    admin_user = await service.set_active(
        acting_admin_id=admin_id, target_admin_id=target_admin_id, is_active=payload.is_active
    )
    return success_response(data=(await _to_response(admin_user, db)).model_dump())


@router.post("/{target_admin_id}/force-password-reset")
async def force_password_reset(
    target_admin_id: uuid.UUID,
    admin_id=Depends(require_permission("admins.manage")),
    db: AsyncSession = Depends(get_db),
    service: PasswordResetService = Depends(get_password_reset_service),
) -> dict:
    admin_user = await service.force_reset(acting_admin_id=admin_id, target_admin_id=target_admin_id)
    return success_response(
        data=(await _to_response(admin_user, db)).model_dump(), message="Password reset required for this admin"
    )


@router.post("/{target_admin_id}/roles")
async def assign_role(
    target_admin_id: uuid.UUID,
    payload: RoleAssignmentRequest,
    admin_id=Depends(require_permission("roles.manage")),
    service: AdminManagementService = Depends(_get_service),
) -> dict:
    await service.assign_role(acting_admin_id=admin_id, target_admin_id=target_admin_id, role_name=payload.role)
    return success_response(message="Role assigned")


@router.delete("/{target_admin_id}/roles/{role_name}")
async def revoke_role(
    target_admin_id: uuid.UUID,
    role_name: str,
    admin_id=Depends(require_permission("roles.manage")),
    service: AdminManagementService = Depends(_get_service),
) -> dict:
    await service.revoke_role(acting_admin_id=admin_id, target_admin_id=target_admin_id, role_name=role_name)
    return success_response(message="Role revoked")
