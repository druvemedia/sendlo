"""Tests for `RbacService` against the real RBAC reference data seeded by
the init migration (`admin_roles`/`permissions`/`role_permissions`) — not
faked, since the whole point is verifying the seeded mapping actually
resolves the way `alembic/versions/f3a8c2d1e6b9_init.py` intends.
"""

import uuid

import pytest

from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.rbac_service import RbacService
from sendlo_shared.security import hash_password


async def _create_admin_with_role(db_session, role_name: str) -> uuid.UUID:
    admin_user = AdminUser(
        email=f"{uuid.uuid4().hex[:8]}@example.com", name="Test Admin", password_hash=hash_password("password123")
    )
    await AdminUserRepository(db_session).save(admin_user)

    rbac_repo = RbacRepository(db_session)
    role = await rbac_repo.get_role_by_name(role_name)
    await rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)
    return admin_user.id


@pytest.mark.asyncio
async def test_super_admin_has_every_permission_regardless_of_role_permissions_rows(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    rbac_repo = RbacRepository(db_session)
    service = RbacService(rbac_repo)

    effective = await service.get_effective_permissions(admin_id)
    all_permission_codes = {p.code for p in await rbac_repo.list_permissions()}

    assert effective == all_permission_codes
    assert "admins.manage" in effective
    assert "roles.manage" in effective


@pytest.mark.asyncio
async def test_analyst_has_only_its_mapped_permissions(db_session):
    """Admin Control Plane project: `features.read` was added to ANALYST's
    grants (broad-read posture — feature metadata is low-risk to read
    widely, see the migration's own docstring) alongside the original
    `dashboard.read`/`users.read` — this pins the current full set rather
    than re-deriving it, so a future accidental grant/revoke is caught."""
    admin_id = await _create_admin_with_role(db_session, "ANALYST")
    service = RbacService(RbacRepository(db_session))

    effective = await service.get_effective_permissions(admin_id)

    assert effective == {"dashboard.read", "users.read", "features.read"}
    assert "plans.write" not in effective
    assert "admins.manage" not in effective


@pytest.mark.asyncio
async def test_admin_role_cannot_manage_other_admins(db_session):
    """ADMIN can read/write plans and read everything else, but creating
    admins / assigning roles is reserved to SUPER_ADMIN (Admin Panel Phase
    0 audit, Section 11)."""
    admin_id = await _create_admin_with_role(db_session, "ADMIN")
    service = RbacService(RbacRepository(db_session))

    effective = await service.get_effective_permissions(admin_id)

    assert "plans.write" in effective
    assert "admins.manage" not in effective
    assert "roles.manage" not in effective


@pytest.mark.asyncio
async def test_admin_with_no_roles_has_no_permissions(db_session):
    admin_user = AdminUser(
        email=f"{uuid.uuid4().hex[:8]}@example.com", name="Roleless", password_hash=hash_password("password123")
    )
    await AdminUserRepository(db_session).save(admin_user)
    service = RbacService(RbacRepository(db_session))

    assert await service.get_effective_permissions(admin_user.id) == set()
    assert await service.has_permission(admin_user.id, "dashboard.read") is False
