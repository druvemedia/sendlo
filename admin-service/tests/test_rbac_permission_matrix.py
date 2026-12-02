"""Admin Control Plane project: a single, explicit permission matrix test
covering every role × every permission code seeded so far, run against the
real RBAC reference data (not faked) — same convention as
`test_rbac_service.py`. This is the authoritative pin for "who can do
what"; a change to any role's grants should be a deliberate edit to
`EXPECTED_MATRIX` below, not a surprise.

`SUPER_ADMIN` is verified separately (it's special-cased in `RbacService`
to implicitly hold every permission regardless of `role_permissions` rows —
already covered by `test_rbac_service.py`'s own dedicated test) rather than
listed row-by-row here.
"""

import uuid

import pytest

from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.rbac_service import RbacService
from sendlo_shared.security import hash_password

# The complete, current permission catalog (26 codes: 11 pre-existing +
# 7 added by the e6a2c9f3d817 migration + 1 added by the Super Admin
# Control Plane project's a9c2e5f708b4 migration (`plans.free.write`) + 2
# added by that same project's c7d4b91a2e63 migration
# (`automations.read`/`instagram.read`) + 1 added by that same project's
# d3b7f92c460a migration (`users.hard_delete`) + 1 added by that same
# project's f6a1c9d3e872 migration (`subscriptions.hard_delete`) + 2 added
# by the Notification Platform project's a2d6f9c1e835 migration
# (`notifications.read`/`notifications.write`) + 1 added by that same
# project's Gate 7 migration `b7e4f2a9c153` (`notifications.send`, zero
# explicit grants — SUPER_ADMIN implicit, same as `users.hard_delete`).
# Exact set, not a subset — a new permission code added later without
# updating this list will fail `test_matrix_covers_every_seeded_permission_
# code` below, forcing a deliberate decision about every role's grant
# rather than a silent gap.
ALL_PERMISSION_CODES = {
    "dashboard.read", "users.read", "users.update", "users.suspend", "users.delete", "users.restore",
    "users.hard_delete",
    "plans.read", "plans.write", "plans.delete", "plans.free.write",
    "subscriptions.read", "subscriptions.write", "subscriptions.hard_delete",
    "payments.read", "audit_logs.read", "admins.manage", "roles.manage", "usage.read",
    "features.read", "features.write", "automations.read", "instagram.read",
    "notifications.read", "notifications.write", "notifications.send",
    # GAP-2 (Review Collector Super Admin surface), migration e2b6a4d91f73 —
    # zero explicit grants, SUPER_ADMIN implicit, same reasoning as
    # `users.hard_delete`/`plans.free.write`: these gate mutating,
    # platform-wide Review Collector configuration, not read-alongside-
    # operational-data visibility.
    "review_ai.read", "review_ai.manage", "review_catalog.read", "review_catalog.manage", "review_context.manage",
    # Sendlo V1.1 account deletion, migration f8c2d6a1b4e9 — approve/reject
    # a user's deletion request. Deliberate decision: zero explicit grants
    # (absent from every EXPECTED_MATRIX role below), SUPER_ADMIN implicit,
    # same as `users.hard_delete`.
    "users.deletion_requests.review",
    # GMB-AUTOFIX M2.5, migration c9e2f4a7d815 — view / record two-person manual resolutions of GMB fixes whose
    # Google write can no longer be checked. Deliberate decision: zero explicit grants (absent from every
    # EXPECTED_MATRIX role below), SUPER_ADMIN implicit, same as `users.hard_delete`.
    "gmb.fix_resolutions.read", "gmb.fix_resolutions.resolve",
}

# role -> exact set of permission codes it should hold (SUPER_ADMIN excluded — see module docstring).
EXPECTED_MATRIX: dict[str, set[str]] = {
    "ADMIN": {
        "dashboard.read", "users.read", "users.update", "users.suspend", "users.delete", "users.restore",
        "plans.read", "plans.write", "plans.delete",
        "subscriptions.read", "subscriptions.write",
        "payments.read", "audit_logs.read", "usage.read",
        "features.read", "features.write", "automations.read", "instagram.read",
        "notifications.read", "notifications.write",
    },
    "SUPPORT": {
        "dashboard.read", "users.read", "users.update", "users.suspend", "users.restore",
        "subscriptions.read", "usage.read", "features.read", "automations.read", "instagram.read",
        "notifications.read",
    },
    "OPERATIONS": {
        "dashboard.read", "users.read", "users.update", "users.suspend", "users.restore",
        "subscriptions.read", "usage.read", "features.read", "automations.read", "instagram.read",
        "notifications.read",
    },
    "ANALYST": {"dashboard.read", "users.read", "features.read"},
    "FINANCE": {
        "dashboard.read", "plans.read", "subscriptions.read", "payments.read", "usage.read", "features.read",
        "automations.read", "instagram.read", "notifications.read",
    },
}


async def _create_admin_with_role(db_session, role_name: str) -> uuid.UUID:
    admin_user = AdminUser(
        email=f"{uuid.uuid4().hex[:8]}@example.com", name="Matrix Test Admin", password_hash=hash_password("password123")
    )
    await AdminUserRepository(db_session).save(admin_user)
    rbac_repo = RbacRepository(db_session)
    role = await rbac_repo.get_role_by_name(role_name)
    await rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)
    return admin_user.id


@pytest.mark.asyncio
async def test_matrix_covers_every_seeded_permission_code(db_session):
    """Guards the matrix itself against drift — if a new permission code
    is ever seeded without a corresponding decision in `ALL_PERMISSION_CODES`/
    `EXPECTED_MATRIX`, this fails loudly instead of the gap going unnoticed."""
    rbac_repo = RbacRepository(db_session)
    seeded_codes = {p.code for p in await rbac_repo.list_permissions()}
    assert seeded_codes == ALL_PERMISSION_CODES


@pytest.mark.asyncio
@pytest.mark.parametrize("role_name", sorted(EXPECTED_MATRIX.keys()))
async def test_role_has_exactly_the_expected_permissions(db_session, role_name):
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    effective = await service.get_effective_permissions(admin_id)

    expected = EXPECTED_MATRIX[role_name]
    missing = expected - effective
    extra = effective - expected
    assert not missing, f"{role_name} is missing expected permissions: {missing}"
    assert not extra, f"{role_name} has unexpected extra permissions: {extra}"


# ---------------------------------------------------------------------
# The specific assertions called out explicitly in the approved plan —
# kept as their own named tests (redundant with the parametrized sweep
# above, deliberately) since these are the exact security properties the
# gate was scoped around and deserve an unambiguous, individually-named
# failure if they ever regress.
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_support_can_suspend_but_not_delete_users(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPPORT")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.suspend") is True
    assert await service.has_permission(admin_id, "users.delete") is False


@pytest.mark.asyncio
async def test_operations_can_suspend_but_not_delete_users(db_session):
    admin_id = await _create_admin_with_role(db_session, "OPERATIONS")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.suspend") is True
    assert await service.has_permission(admin_id, "users.delete") is False


@pytest.mark.asyncio
async def test_admin_can_delete_users(db_session):
    admin_id = await _create_admin_with_role(db_session, "ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.delete") is True


@pytest.mark.asyncio
async def test_super_admin_can_delete_users(db_session):
    """SUPER_ADMIN's grant is implicit (special-cased in `RbacService`, not
    a `role_permissions` row) — verified directly here rather than via
    `EXPECTED_MATRIX`, which deliberately excludes SUPER_ADMIN."""
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.delete") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("role_name", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_super_admin_can_write_the_free_plan(db_session, role_name):
    """Super Admin Control Plane project (Free Plan §6f/D2): `plans.free.write`
    is granted to zero roles explicitly (see a9c2e5f708b4's migration) —
    every non-SUPER_ADMIN role, including ADMIN (which already holds the
    broader `plans.write`), must be denied this specific permission."""
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "plans.free.write") is False


@pytest.mark.asyncio
async def test_super_admin_can_write_the_free_plan(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "plans.free.write") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("role_name", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_super_admin_can_hard_delete_users(db_session, role_name):
    """Super Admin Control Plane project (Part C1/H5): `users.hard_delete`
    is granted to zero roles explicitly (see d3b7f92c460a's migration) —
    every non-SUPER_ADMIN role, including ADMIN (which already holds the
    narrower `users.delete` soft-delete permission), must be denied this
    irreversible, cross-service action."""
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.hard_delete") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("role_name", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_super_admin_can_review_deletion_requests(db_session, role_name):
    """Sendlo V1.1: approving or rejecting a user's account deletion request
    is SUPER_ADMIN-only (f8c2d6a1b4e9, zero explicit grants) — including
    ADMIN/SUPPORT/OPERATIONS, which hold `users.restore`/`users.suspend`."""
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.deletion_requests.review") is False


@pytest.mark.asyncio
async def test_super_admin_can_review_deletion_requests(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.deletion_requests.review") is True


@pytest.mark.asyncio
async def test_super_admin_can_hard_delete_users(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "users.hard_delete") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("role_name", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_super_admin_can_hard_delete_subscriptions(db_session, role_name):
    """Super Admin Control Plane project (Part C2): `subscriptions.hard_delete`
    is granted to zero roles explicitly (see f6a1c9d3e872's migration) —
    every non-SUPER_ADMIN role, including ADMIN (which already holds the
    broader `subscriptions.write`), must be denied this irreversible action."""
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "subscriptions.hard_delete") is False


@pytest.mark.asyncio
async def test_super_admin_can_hard_delete_subscriptions(db_session):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, "subscriptions.hard_delete") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", ["review_ai.read", "review_ai.manage", "review_catalog.read", "review_catalog.manage", "review_context.manage"]
)
@pytest.mark.parametrize("role_name", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_super_admin_holds_review_collector_permissions(db_session, role_name, code):
    """GAP-2: none of the five `review_*` codes are granted to any
    non-SUPER_ADMIN role (migration e2b6a4d91f73 inserts zero
    `role_permissions` rows) — ordinary business owners are a completely
    separate JWT trust domain and were never a candidate for this grant."""
    admin_id = await _create_admin_with_role(db_session, role_name)
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, code) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", ["review_ai.read", "review_ai.manage", "review_catalog.read", "review_catalog.manage", "review_context.manage"]
)
async def test_super_admin_holds_every_review_collector_permission(db_session, code):
    admin_id = await _create_admin_with_role(db_session, "SUPER_ADMIN")
    service = RbacService(RbacRepository(db_session))

    assert await service.has_permission(admin_id, code) is True
