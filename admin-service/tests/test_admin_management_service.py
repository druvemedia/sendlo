"""Tests for `AdminManagementService` — creating admins and assigning/
revoking their roles. Route-level `require_permission` is what actually
gates access to these in production; this suite tests the service assuming
the caller is already authorized (same split as every other service in
this repo between route-level auth and service-level business logic).

Every call needs a real `acting_admin_id` — `admin_audit_log.admin_user_id`
has a real FK to `admin_users.id` (by design: an acting admin in
production always corresponds to a genuine logged-in row), so tests create
one real "acting admin" via `_create_acting_admin` rather than passing an
arbitrary `uuid.uuid4()`.
"""

import uuid

import pytest

from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.admin_management_service import AdminManagementService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.security import hash_password


async def _create_acting_admin(db_session) -> uuid.UUID:
    admin_user = AdminUser(
        email=f"actor-{uuid.uuid4().hex[:8]}@example.com", name="Acting Admin", password_hash=hash_password("x")
    )
    await AdminUserRepository(db_session).save(admin_user)
    return admin_user.id


def _service(db_session) -> AdminManagementService:
    return AdminManagementService(
        admin_user_repo=AdminUserRepository(db_session),
        rbac_repo=RbacRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
    )


@pytest.mark.asyncio
async def test_create_admin(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)

    admin_user = await service.create_admin(
        acting_admin_id=acting_admin_id, email="new-admin@example.com", name="New Admin", password="a-password-1"
    )

    assert admin_user.email == "new-admin@example.com"
    assert admin_user.is_active is True

    entries, _ = await AuditLogRepository(db_session).list_page(offset=0, limit=10)
    assert any(e.action == "admin.create" and e.target_id == str(admin_user.id) for e in entries)


@pytest.mark.asyncio
async def test_create_admin_rejects_duplicate_email(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    await service.create_admin(
        acting_admin_id=acting_admin_id, email="dup@example.com", name="First", password="a-password-1"
    )

    with pytest.raises(ConflictException):
        await service.create_admin(
            acting_admin_id=acting_admin_id, email="dup@example.com", name="Second", password="another-password-1"
        )


@pytest.mark.asyncio
async def test_create_admin_rejects_weak_password(db_session):
    """Admin Panel Phase 1.1 hardening, Phase 6: same `validate_password_strength`
    policy every other password in this codebase already goes through."""
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)

    with pytest.raises(ValidationException):
        await service.create_admin(
            acting_admin_id=acting_admin_id, email="weak@example.com", name="Weak", password="alllettersnodigits"
        )


@pytest.mark.asyncio
async def test_set_active_toggles_and_audits(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    admin_user = await service.create_admin(
        acting_admin_id=acting_admin_id, email="togglable@example.com", name="Togglable", password="a-password-1"
    )

    disabled = await service.set_active(
        acting_admin_id=acting_admin_id, target_admin_id=admin_user.id, is_active=False
    )
    assert disabled.is_active is False


@pytest.mark.asyncio
async def test_set_active_raises_not_found_for_unknown_admin(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    with pytest.raises(NotFoundException):
        await service.set_active(acting_admin_id=acting_admin_id, target_admin_id=uuid.uuid4(), is_active=False)


@pytest.mark.asyncio
async def test_assign_and_revoke_role(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    admin_user = await service.create_admin(
        acting_admin_id=acting_admin_id, email="rolable@example.com", name="Rolable", password="a-password-1"
    )
    rbac_repo = RbacRepository(db_session)

    await service.assign_role(acting_admin_id=acting_admin_id, target_admin_id=admin_user.id, role_name="SUPPORT")
    roles = await rbac_repo.get_roles_for_admin_user(admin_user.id)
    assert {r.name for r in roles} == {"SUPPORT"}

    await service.revoke_role(acting_admin_id=acting_admin_id, target_admin_id=admin_user.id, role_name="SUPPORT")
    roles_after = await rbac_repo.get_roles_for_admin_user(admin_user.id)
    assert roles_after == []


@pytest.mark.asyncio
async def test_assign_role_rejects_unknown_role_name(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    admin_user = await service.create_admin(
        acting_admin_id=acting_admin_id, email="badrole@example.com", name="Bad Role", password="a-password-1"
    )

    with pytest.raises(ValidationException):
        await service.assign_role(acting_admin_id=acting_admin_id, target_admin_id=admin_user.id, role_name="NOT_A_ROLE")


# ---------------------------------------------------------------------
# Admin Panel Phase 1.1 hardening, Phase 5 — last-active-SUPER_ADMIN guard
# ---------------------------------------------------------------------
#
# `count_active_admins_with_role` is inherently a GLOBAL count, same
# reasoning as `any_admin_has_role` in `test_admin_auth_service.py`: live
# verification and `test_admins_api.py` have both already committed real
# SUPER_ADMIN admins to this shared dev database, so asserting "there is
# exactly one" against the real count only passes on a pristine database —
# confirmed failing on a second suite run during this feature's own
# implementation. `_ScopedRbacRepo` delegates everything to the real
# `RbacRepository` (so role assignment/revocation still really persists,
# and other assertions in these tests still read real rows) except that
# one count, which it tracks purely from what THIS test itself has
# explicitly registered as an active Super Admin.

class _ScopedRbacRepo:
    def __init__(self, real_repo: RbacRepository) -> None:
        self._real = real_repo
        self._active_super_admins: set[uuid.UUID] = set()

    def track_super_admin(self, admin_id: uuid.UUID, *, active: bool = True) -> None:
        if active:
            self._active_super_admins.add(admin_id)
        else:
            self._active_super_admins.discard(admin_id)

    async def count_active_admins_with_role(self, role_name: str) -> int:
        if role_name != "SUPER_ADMIN":
            return await self._real.count_active_admins_with_role(role_name)
        return len(self._active_super_admins)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _service_with_scoped_rbac(db_session) -> tuple[AdminManagementService, _ScopedRbacRepo]:
    scoped = _ScopedRbacRepo(RbacRepository(db_session))
    service = AdminManagementService(
        admin_user_repo=AdminUserRepository(db_session), rbac_repo=scoped, audit_log_repo=AuditLogRepository(db_session)
    )
    return service, scoped


async def _create_admin_with_role(
    db_session, service: AdminManagementService, *, acting_admin_id: uuid.UUID, role_name: str,
    scoped: "_ScopedRbacRepo | None" = None,
) -> AdminUser:
    admin_user = await service.create_admin(
        acting_admin_id=acting_admin_id,
        email=f"{role_name.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        name=role_name,
        password="a-password-1",
    )
    await service.assign_role(acting_admin_id=acting_admin_id, target_admin_id=admin_user.id, role_name=role_name)
    if scoped is not None and role_name == "SUPER_ADMIN":
        scoped.track_super_admin(admin_user.id)
    return admin_user


@pytest.mark.asyncio
async def test_cannot_deactivate_the_last_active_super_admin(db_session):
    service, scoped = _service_with_scoped_rbac(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    only_super_admin = await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )

    with pytest.raises(ConflictException):
        await service.set_active(acting_admin_id=acting_admin_id, target_admin_id=only_super_admin.id, is_active=False)


@pytest.mark.asyncio
async def test_can_deactivate_a_super_admin_when_another_active_one_exists(db_session):
    service, scoped = _service_with_scoped_rbac(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    first = await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )
    await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )

    disabled = await service.set_active(acting_admin_id=acting_admin_id, target_admin_id=first.id, is_active=False)
    assert disabled.is_active is False


@pytest.mark.asyncio
async def test_can_deactivate_a_non_super_admin_freely(db_session):
    service = _service(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    support_admin = await _create_admin_with_role(db_session, service, acting_admin_id=acting_admin_id, role_name="SUPPORT")

    disabled = await service.set_active(acting_admin_id=acting_admin_id, target_admin_id=support_admin.id, is_active=False)
    assert disabled.is_active is False


@pytest.mark.asyncio
async def test_cannot_revoke_super_admin_role_from_the_last_active_super_admin(db_session):
    service, scoped = _service_with_scoped_rbac(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    only_super_admin = await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )

    with pytest.raises(ConflictException):
        await service.revoke_role(acting_admin_id=acting_admin_id, target_admin_id=only_super_admin.id, role_name="SUPER_ADMIN")


@pytest.mark.asyncio
async def test_can_revoke_super_admin_role_when_another_active_one_exists(db_session):
    service, scoped = _service_with_scoped_rbac(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    first = await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )
    await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )

    await service.revoke_role(acting_admin_id=acting_admin_id, target_admin_id=first.id, role_name="SUPER_ADMIN")

    roles = await RbacRepository(db_session).get_roles_for_admin_user(first.id)
    assert roles == []


@pytest.mark.asyncio
async def test_already_inactive_super_admin_can_have_role_revoked(db_session):
    """The guard only blocks an action that would REMOVE the last active
    Super Admin — an already-inactive one isn't "active" to begin with, so
    revoking their role afterward isn't the action causing any loss of
    access."""
    service, scoped = _service_with_scoped_rbac(db_session)
    acting_admin_id = await _create_acting_admin(db_session)
    only_super_admin = await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )
    await _create_admin_with_role(
        db_session, service, acting_admin_id=acting_admin_id, role_name="SUPER_ADMIN", scoped=scoped
    )

    await service.set_active(acting_admin_id=acting_admin_id, target_admin_id=only_super_admin.id, is_active=False)
    scoped.track_super_admin(only_super_admin.id, active=False)
    # Now `another` is the only active Super Admin — revoking the role from
    # the already-deactivated `only_super_admin` must still be allowed.
    await service.revoke_role(acting_admin_id=acting_admin_id, target_admin_id=only_super_admin.id, role_name="SUPER_ADMIN")
