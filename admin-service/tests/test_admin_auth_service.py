"""Tests for `AdminAuthService` — bootstrap, login, refresh, and logout.

`admin_user_repo`/`audit_log_repo`/`session_repo` use `db_session` (rolled
back after every test, as usual). `rbac_repo` for the bootstrap-success/
login tests uses `_FakeRbacRepoForBootstrap` instead of the real
`RbacRepository`: `any_admin_has_role("SUPER_ADMIN")` is inherently a
GLOBAL check by design (it must see every Super Admin ever created,
anywhere, to enforce "bootstrap succeeds at most once, ever") — which
makes it fundamentally incompatible with `db_session`'s rolled-back-
transaction isolation. Reads inside that transaction still see rows OTHER
tests already committed for real via `database.session_scope()`
(`test_admins_api.py` creates real SUPER_ADMIN-role admins on purpose, to
test RBAC), so asserting "no Super Admin exists yet" against the real
`RbacRepository` only passes on a pristine database — confirmed failing on
a second suite run during this feature's own implementation. The fake
tracks assignment in memory instead, deterministic regardless of what any
other test has ever committed for real.
"""

import uuid

import pytest

from app.core.config import Settings
from app.repositories.admin_session_repository import AdminSessionRepository
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.admin_auth_service import AdminAuthService
from sendlo_shared.exceptions import ConflictException, UnauthorizedException, ValidationException
from sendlo_shared.security.jwt import decode_token


async def _session_id_from_token(settings: Settings, access_token: str) -> uuid.UUID:
    payload = decode_token(
        access_token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return uuid.UUID(payload.sid)


class _FakeRbacRepoForBootstrap:
    """See module docstring. Only implements what `AdminAuthService` calls."""

    def __init__(self, super_admin_role) -> None:
        self._super_admin_role = super_admin_role
        self._assigned = False

    async def any_admin_has_role(self, role_name: str) -> bool:
        return role_name == "SUPER_ADMIN" and self._assigned

    async def get_role_by_name(self, name: str):
        return self._super_admin_role if name == "SUPER_ADMIN" else None

    async def assign_role(self, *, admin_user_id, role_id) -> None:
        self._assigned = True


def _settings(**overrides) -> Settings:
    base = {
        "admin_bootstrap_email": "root@example.com",
        "admin_bootstrap_secret": "correct-secret",
        "jwt_secret_key": "test-admin-jwt-secret",
        "jwt_algorithm": "HS256",
        "jwt_issuer": "sendlo-admin",
        "jwt_audience": "sendlo-admin-api",
        "access_token_expire_minutes": 30,
        "refresh_token_expire_days": 7,
    }
    base.update(overrides)
    return Settings(**base)


async def _service_with_fake_rbac(db_session, settings: Settings) -> AdminAuthService:
    super_admin_role = await RbacRepository(db_session).get_role_by_name("SUPER_ADMIN")
    return AdminAuthService(
        settings=settings,
        admin_user_repo=AdminUserRepository(db_session),
        rbac_repo=_FakeRbacRepoForBootstrap(super_admin_role),
        audit_log_repo=AuditLogRepository(db_session),
        session_repo=AdminSessionRepository(db_session),
    )


def _service_with_real_rbac(db_session, settings: Settings) -> AdminAuthService:
    return AdminAuthService(
        settings=settings,
        admin_user_repo=AdminUserRepository(db_session),
        rbac_repo=RbacRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        session_repo=AdminSessionRepository(db_session),
    )


@pytest.mark.asyncio
async def test_bootstrap_creates_a_super_admin(db_session):
    service = await _service_with_fake_rbac(db_session, _settings())

    admin_user = await service.bootstrap_super_admin(
        presented_secret="correct-secret", name="Root Admin", password="a-real-password-1"
    )

    assert admin_user.email == "root@example.com"
    assert admin_user.is_active is True


@pytest.mark.asyncio
async def test_bootstrap_rejects_wrong_secret(db_session):
    # Fails before ever consulting rbac_repo, so the real one is fine here.
    service = _service_with_real_rbac(db_session, _settings())

    with pytest.raises(UnauthorizedException):
        await service.bootstrap_super_admin(
            presented_secret="wrong-secret", name="Root Admin", password="a-real-password-1"
        )


@pytest.mark.asyncio
async def test_bootstrap_is_inert_when_unconfigured(db_session):
    service = _service_with_real_rbac(db_session, _settings(admin_bootstrap_email=None, admin_bootstrap_secret=None))

    with pytest.raises(ValidationException):
        await service.bootstrap_super_admin(
            presented_secret="anything", name="Root Admin", password="a-real-password-1"
        )


@pytest.mark.asyncio
async def test_bootstrap_rejects_weak_password(db_session):
    """Admin Panel Phase 1.1 hardening, Phase 6: admin passwords now go
    through the same `validate_password_strength` policy every other
    password in this codebase does."""
    service = await _service_with_fake_rbac(db_session, _settings())

    with pytest.raises(ValidationException):
        await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="allletters")


@pytest.mark.asyncio
async def test_bootstrap_refuses_a_second_time_once_a_super_admin_exists(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")

    with pytest.raises(ConflictException):
        await service.bootstrap_super_admin(
            presented_secret="correct-secret", name="Someone Else", password="another-password-1"
        )


@pytest.mark.asyncio
async def test_login_succeeds_with_correct_credentials(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")

    admin_user, tokens = await service.login(email="root@example.com", password="a-real-password-1")

    assert admin_user.email == "root@example.com"
    assert isinstance(tokens.access_token, str) and tokens.access_token
    assert isinstance(tokens.refresh_token, str) and tokens.refresh_token
    assert tokens.access_token != tokens.refresh_token
    assert tokens.expires_in == settings.access_token_expire_minutes * 60


@pytest.mark.asyncio
async def test_login_persists_a_session(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")

    admin_user, tokens = await service.login(email="root@example.com", password="a-real-password-1")

    session_id = await _session_id_from_token(settings, tokens.access_token)
    session_record = await AdminSessionRepository(db_session).get_by_id(session_id)
    assert session_record is not None
    assert session_record.admin_user_id == admin_user.id
    assert session_record.revoked_at is None


@pytest.mark.asyncio
async def test_login_rejects_wrong_password(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")

    with pytest.raises(UnauthorizedException):
        await service.login(email="root@example.com", password="wrong-password-1")


@pytest.mark.asyncio
async def test_login_rejects_unknown_email(db_session):
    service = _service_with_real_rbac(db_session, _settings())

    with pytest.raises(UnauthorizedException):
        await service.login(email="nobody@example.com", password="whatever-1")


@pytest.mark.asyncio
async def test_login_blocked_when_password_reset_required(db_session):
    """Checked only after credentials are confirmed correct — see the
    service's own comment on why the order matters."""
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    admin_user = await service.bootstrap_super_admin(
        presented_secret="correct-secret", name="Root Admin", password="a-real-password-1"
    )
    admin_user.password_reset_required = True
    await AdminUserRepository(db_session).save(admin_user)

    with pytest.raises(ValidationException):
        await service.login(email="root@example.com", password="a-real-password-1")


@pytest.mark.asyncio
async def test_login_with_reset_required_still_rejects_wrong_password_first(db_session):
    """A wrong password must still fail as "invalid credentials," not leak
    "this account requires a reset" to someone who doesn't know the
    password."""
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    admin_user = await service.bootstrap_super_admin(
        presented_secret="correct-secret", name="Root Admin", password="a-real-password-1"
    )
    admin_user.password_reset_required = True
    await AdminUserRepository(db_session).save(admin_user)

    with pytest.raises(UnauthorizedException):
        await service.login(email="root@example.com", password="totally-wrong-1")


@pytest.mark.asyncio
async def test_refresh_rotates_the_token_and_keeps_the_same_session(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")
    _, first_tokens = await service.login(email="root@example.com", password="a-real-password-1")

    second_tokens = await service.refresh(raw_refresh_token=first_tokens.refresh_token)

    assert second_tokens.refresh_token != first_tokens.refresh_token
    assert second_tokens.access_token != first_tokens.access_token


@pytest.mark.asyncio
async def test_refresh_reuse_detection_revokes_the_session(db_session):
    """Presenting an already-rotated-out refresh token a second time must
    revoke the whole session defensively — same behavior as auth-service's
    identical reuse-detection check."""
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")
    _, first_tokens = await service.login(email="root@example.com", password="a-real-password-1")

    await service.refresh(raw_refresh_token=first_tokens.refresh_token)  # rotates it out

    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=first_tokens.refresh_token)  # replay

    # The session is now revoked entirely — even the legitimately-rotated
    # second refresh token (from the first `refresh()` call above) no
    # longer works, since reuse detection revoked the whole session, not
    # just the presented token.
    session_id = await _session_id_from_token(settings, first_tokens.access_token)
    session_record = await AdminSessionRepository(db_session).get_by_id(session_id)
    assert session_record.revoked_at is not None


@pytest.mark.asyncio
async def test_refresh_rejects_a_revoked_session(db_session):
    settings = _settings()
    service = await _service_with_fake_rbac(db_session, settings)
    await service.bootstrap_super_admin(presented_secret="correct-secret", name="Root Admin", password="a-real-password-1")
    _, tokens = await service.login(email="root@example.com", password="a-real-password-1")

    session_id = await _session_id_from_token(settings, tokens.access_token)
    await service.logout(session_id=session_id)

    with pytest.raises(UnauthorizedException):
        await service.refresh(raw_refresh_token=tokens.refresh_token)


@pytest.mark.asyncio
async def test_logout_is_idempotent(db_session):
    service = _service_with_real_rbac(db_session, _settings())
    # An unknown session id must not raise — logout is meant to always
    # succeed from the caller's perspective.
    await service.logout(session_id=uuid.uuid4())
