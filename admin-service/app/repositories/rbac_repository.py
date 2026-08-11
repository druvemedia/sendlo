"""Persistence for roles, permissions, and their assignments — grouped in
one repository since RBAC reads are always joins across these three small
reference tables together."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_role import AdminRole
from app.models.admin_user import AdminUser
from app.models.admin_user_role import AdminUserRole
from app.models.permission import Permission
from app.models.role_permission import RolePermission


class RbacRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_roles(self) -> list[AdminRole]:
        stmt = select(AdminRole).order_by(AdminRole.name)
        return list(await self._session.scalars(stmt))

    async def get_role_by_name(self, name: str) -> AdminRole | None:
        stmt = select(AdminRole).where(AdminRole.name == name)
        return await self._session.scalar(stmt)

    async def any_admin_has_role(self, role_name: str) -> bool:
        stmt = (
            select(AdminUserRole.admin_user_id)
            .join(AdminRole, AdminRole.id == AdminUserRole.role_id)
            .where(AdminRole.name == role_name)
            .limit(1)
        )
        return (await self._session.scalar(stmt)) is not None

    async def get_role_by_id(self, role_id: uuid.UUID) -> AdminRole | None:
        return await self._session.get(AdminRole, role_id)

    async def count_active_admins_with_role(self, role_name: str) -> int:
        """Used to guard against removing the last active admin holding a
        given role (Admin Panel Phase 1.1 hardening, Phase 5 — specifically
        `SUPER_ADMIN`, so a deactivate/revoke-role action can never lock the
        platform out of administration entirely)."""
        stmt = (
            select(func.count(func.distinct(AdminUserRole.admin_user_id)))
            .select_from(AdminUserRole)
            .join(AdminRole, AdminRole.id == AdminUserRole.role_id)
            .join(AdminUser, AdminUser.id == AdminUserRole.admin_user_id)
            .where(AdminRole.name == role_name, AdminUser.is_active.is_(True))
        )
        return int(await self._session.scalar(stmt) or 0)

    async def list_permissions(self) -> list[Permission]:
        stmt = select(Permission).order_by(Permission.code)
        return list(await self._session.scalars(stmt))

    async def get_roles_for_admin_user(self, admin_user_id: uuid.UUID) -> list[AdminRole]:
        stmt = (
            select(AdminRole)
            .join(AdminUserRole, AdminUserRole.role_id == AdminRole.id)
            .where(AdminUserRole.admin_user_id == admin_user_id)
        )
        return list(await self._session.scalars(stmt))

    async def get_permission_codes_for_roles(self, role_ids: list[uuid.UUID]) -> set[str]:
        if not role_ids:
            return set()
        stmt = (
            select(Permission.code)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id.in_(role_ids))
        )
        return set(await self._session.scalars(stmt))

    async def assign_role(self, *, admin_user_id: uuid.UUID, role_id: uuid.UUID) -> None:
        existing = await self._session.get(AdminUserRole, {"admin_user_id": admin_user_id, "role_id": role_id})
        if existing is not None:
            return
        self._session.add(AdminUserRole(admin_user_id=admin_user_id, role_id=role_id))
        await self._session.flush()

    async def revoke_role(self, *, admin_user_id: uuid.UUID, role_id: uuid.UUID) -> None:
        existing = await self._session.get(AdminUserRole, {"admin_user_id": admin_user_id, "role_id": role_id})
        if existing is not None:
            await self._session.delete(existing)
            await self._session.flush()
