"""Creating admin users and assigning/revoking their roles. Route-level
`require_permission("admins.manage" | "roles.manage")` gates access to
these — this service assumes the caller is already authorized and only
records the resulting audit trail.

Both `set_active(False)` and `revoke_role("SUPER_ADMIN")` guard against
removing the platform's LAST active Super Admin (Admin Panel Phase 1.1
hardening, Phase 5) — without this, a Super Admin could accidentally
deactivate themselves (or the only other remaining Super Admin) with no
way back in short of a manual DB fix. The check re-reads the live count
inside the same transaction as the mutation, so two concurrent requests
against the last two Super Admins each see a count of 2 and neither alone
is blocked — but SQLAlchemy's default `SELECT ... FOR UPDATE`-free read
here is deliberately not race-proof against a true concurrent double-revoke
(see the Phase 1.1 audit's own note that this needs its own test); accepted
as sufficient for this MVP-scale, low-concurrency admin surface.
"""

import uuid

from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.rbac_service import SUPER_ADMIN_ROLE_NAME
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.security import hash_password
from sendlo_shared.validators.password import validate_password_strength


class AdminManagementService:
    def __init__(
        self,
        *,
        admin_user_repo: AdminUserRepository,
        rbac_repo: RbacRepository,
        audit_log_repo: AuditLogRepository,
    ) -> None:
        self._admin_user_repo = admin_user_repo
        self._rbac_repo = rbac_repo
        self._audit_log_repo = audit_log_repo

    async def create_admin(
        self, *, acting_admin_id: uuid.UUID, email: str, name: str, password: str
    ) -> AdminUser:
        if await self._admin_user_repo.get_by_email(email) is not None:
            raise ConflictException("An admin with this email already exists")

        validate_password_strength(password)

        admin_user = AdminUser(email=email, name=name, password_hash=hash_password(password), is_active=True)
        await self._admin_user_repo.save(admin_user)

        await self._audit_log_repo.record(
            admin_user_id=acting_admin_id,
            action="admin.create",
            target_type="admin_user",
            target_id=str(admin_user.id),
            payload={"email": email, "name": name},
        )
        return admin_user

    async def _would_remove_last_super_admin(self, admin_user: AdminUser) -> bool:
        if not admin_user.is_active:
            return False  # already inactive — not the action removing them
        roles = await self._rbac_repo.get_roles_for_admin_user(admin_user.id)
        if not any(role.name == SUPER_ADMIN_ROLE_NAME for role in roles):
            return False
        return await self._rbac_repo.count_active_admins_with_role(SUPER_ADMIN_ROLE_NAME) <= 1

    async def set_active(self, *, acting_admin_id: uuid.UUID, target_admin_id: uuid.UUID, is_active: bool) -> AdminUser:
        admin_user = await self._admin_user_repo.get_by_id(target_admin_id)
        if admin_user is None:
            raise NotFoundException("Admin not found")

        if not is_active and await self._would_remove_last_super_admin(admin_user):
            raise ConflictException("Cannot deactivate the last active Super Admin")

        previous = admin_user.is_active
        admin_user.is_active = is_active
        await self._admin_user_repo.save(admin_user)

        await self._audit_log_repo.record(
            admin_user_id=acting_admin_id,
            action="admin.set_active",
            target_type="admin_user",
            target_id=str(admin_user.id),
            payload={"previous_is_active": previous, "is_active": is_active},
        )
        return admin_user

    async def assign_role(self, *, acting_admin_id: uuid.UUID, target_admin_id: uuid.UUID, role_name: str) -> None:
        admin_user = await self._admin_user_repo.get_by_id(target_admin_id)
        if admin_user is None:
            raise NotFoundException("Admin not found")

        role = await self._rbac_repo.get_role_by_name(role_name)
        if role is None:
            raise ValidationException(f"Unknown role '{role_name}'")

        await self._rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)
        await self._audit_log_repo.record(
            admin_user_id=acting_admin_id,
            action="admin.assign_role",
            target_type="admin_user",
            target_id=str(admin_user.id),
            payload={"role": role_name},
        )

    async def revoke_role(self, *, acting_admin_id: uuid.UUID, target_admin_id: uuid.UUID, role_name: str) -> None:
        admin_user = await self._admin_user_repo.get_by_id(target_admin_id)
        if admin_user is None:
            raise NotFoundException("Admin not found")

        role = await self._rbac_repo.get_role_by_name(role_name)
        if role is None:
            raise ValidationException(f"Unknown role '{role_name}'")

        if role_name == SUPER_ADMIN_ROLE_NAME and await self._would_remove_last_super_admin(admin_user):
            raise ConflictException("Cannot revoke SUPER_ADMIN from the last active Super Admin")

        await self._rbac_repo.revoke_role(admin_user_id=admin_user.id, role_id=role.id)
        await self._audit_log_repo.record(
            admin_user_id=acting_admin_id,
            action="admin.revoke_role",
            target_type="admin_user",
            target_id=str(admin_user.id),
            payload={"role": role_name},
        )
