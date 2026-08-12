"""Shared test helpers for admin-service's API-layer tests.

`create_real_admin` commits a real `AdminUser` (+ role assignments) via the
app's own `database` singleton, not the `db_session` rollback fixture —
API tests exercise `TestClient` against the real app, which reads through
its own connection via `get_db` and would never see an uncommitted
savepoint. Same accepted pattern as `payment-service/tests/test_plans_api.py`
et al.: rows created this way are never cleaned up afterward (harmless test
data in an isolated dev DB), same tradeoff already made throughout this
codebase's test suite.
"""

import uuid

from app.core.config import get_settings
from app.db.session import database
from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from sendlo_shared.security import create_access_token, hash_password


async def create_real_admin(*, roles: list[str]) -> tuple[AdminUser, str]:
    async with database.session_scope() as session:
        admin_user = AdminUser(
            email=f"test-{uuid.uuid4().hex[:10]}@example.com",
            name="Test Admin",
            password_hash=hash_password("irrelevant-for-token-auth"),
        )
        await AdminUserRepository(session).save(admin_user)

        rbac_repo = RbacRepository(session)
        for role_name in roles:
            role = await rbac_repo.get_role_by_name(role_name)
            await rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)

    await database.dispose()

    settings = get_settings()
    token = create_access_token(
        subject=str(admin_user.id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return admin_user, token


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def create_real_admin_with_password(*, roles: list[str], password: str = "a-real-password-1") -> AdminUser:
    """Unlike `create_real_admin`, this sets a REAL, known password so the
    caller can exercise `/auth/login` for real — needed for
    refresh/logout/password-reset tests, since only a genuine `/auth/login`
    call creates an `AdminSession` row and embeds a `sid` claim (`
    create_real_admin`'s directly-minted token has neither)."""
    async with database.session_scope() as session:
        admin_user = AdminUser(
            email=f"test-{uuid.uuid4().hex[:10]}@example.com",
            name="Test Admin",
            password_hash=hash_password(password),
        )
        await AdminUserRepository(session).save(admin_user)

        rbac_repo = RbacRepository(session)
        for role_name in roles:
            role = await rbac_repo.get_role_by_name(role_name)
            await rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)

    await database.dispose()
    return admin_user
