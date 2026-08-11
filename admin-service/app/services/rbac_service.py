"""Computes an admin user's effective permission set. `SUPER_ADMIN` is
special-cased to implicitly hold every known permission, independent of
`role_permissions` rows — so a mistake in the seeded mapping (or a future
permission added without updating the mapping) can never lock every admin
out of everything."""

import uuid

from app.repositories.rbac_repository import RbacRepository

SUPER_ADMIN_ROLE_NAME = "SUPER_ADMIN"


class RbacService:
    def __init__(self, rbac_repo: RbacRepository) -> None:
        self._rbac_repo = rbac_repo

    async def get_effective_permissions(self, admin_user_id: uuid.UUID) -> set[str]:
        roles = await self._rbac_repo.get_roles_for_admin_user(admin_user_id)
        if any(role.name == SUPER_ADMIN_ROLE_NAME for role in roles):
            permissions = await self._rbac_repo.list_permissions()
            return {permission.code for permission in permissions}
        role_ids = [role.id for role in roles]
        return await self._rbac_repo.get_permission_codes_for_roles(role_ids)

    async def get_role_names(self, admin_user_id: uuid.UUID) -> list[str]:
        roles = await self._rbac_repo.get_roles_for_admin_user(admin_user_id)
        return [role.name for role in roles]

    async def has_permission(self, admin_user_id: uuid.UUID, code: str) -> bool:
        return code in await self.get_effective_permissions(admin_user_id)
