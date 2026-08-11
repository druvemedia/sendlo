"""Super Admin bootstrap, admin login, session-backed refresh, and logout.

Bootstrap is a one-time, environment-protected path (Admin Panel Phase 0
audit, approved addition to Phase 1): `ADMIN_BOOTSTRAP_EMAIL`/
`ADMIN_BOOTSTRAP_SECRET` are env-supplied, never DB-stored, and no password
is ever seeded — the caller sets their own password at bootstrap time. It
becomes permanently inert the moment any `SUPER_ADMIN` role assignment
exists, checked freshly on every call, so leaving the env vars set after
first use is inert rather than merely discouraged.

Session lifecycle (Admin Panel Phase 1.1 hardening, Phase 2/3) deliberately
mirrors `auth-service/app/services/auth_service.py`'s `refresh`/`logout`:
short-lived access token + longer-lived, rotating, DB-tracked refresh
token, with the same reuse-detection behavior (a refresh token presented
twice — the second time necessarily a replay, since rotation always
invalidates the previous hash — revokes the whole session defensively).
Logout revokes the session row, which blocks minting any *new* access
token; an already-issued access token remains valid for its own (short)
remaining lifetime — see this module's own audit for why that residual
window is an accepted, bounded tradeoff rather than a bug.
"""

import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt as pyjwt

from app.core.config import Settings
from app.models.admin_session import AdminSession
from app.models.admin_user import AdminUser
from app.repositories.admin_session_repository import AdminSessionRepository, hash_refresh_token
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.rbac_repository import RbacRepository
from app.services.rbac_service import SUPER_ADMIN_ROLE_NAME
from sendlo_shared.exceptions import ConflictException, UnauthorizedException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.security import create_access_token, create_refresh_token, hash_password, verify_password
from sendlo_shared.security.jwt import TokenType, decode_token
from sendlo_shared.validators.password import validate_password_strength

logger = get_logger("admin-service.admin_auth_service")

# A precomputed Argon2 hash of a fixed, never-used password. Verified
# against on every login attempt for an email that doesn't exist, so
# `verify_password`'s Argon2 cost is paid identically whether the account
# exists or not (Admin Panel Phase 1.1 hardening, Phase 6) — closes the
# timing side-channel the audit found: without this, an unknown email
# short-circuited before ever calling the deliberately-slow Argon2 verify,
# letting a timed request distinguish "unknown email" from "known email,
# wrong password" even though the response body is identical either way.
_DUMMY_PASSWORD_HASH = hash_password("dummy-password-never-assigned-to-any-real-account")


class TokenPair:
    """Plain data holder — not a Pydantic schema, since this is an internal
    service-to-route handoff, not a wire shape (the route builds the actual
    response schema)."""

    def __init__(self, *, access_token: str, refresh_token: str, expires_in: int) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_in = expires_in


class AdminAuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        admin_user_repo: AdminUserRepository,
        rbac_repo: RbacRepository,
        audit_log_repo: AuditLogRepository,
        session_repo: AdminSessionRepository,
    ) -> None:
        self._settings = settings
        self._admin_user_repo = admin_user_repo
        self._rbac_repo = rbac_repo
        self._audit_log_repo = audit_log_repo
        self._session_repo = session_repo

    async def bootstrap_super_admin(self, *, presented_secret: str, name: str, password: str) -> AdminUser:
        if not self._settings.admin_bootstrap_email or not self._settings.admin_bootstrap_secret:
            raise ValidationException("Bootstrap is not configured on this deployment")

        if not secrets.compare_digest(presented_secret, self._settings.admin_bootstrap_secret):
            raise UnauthorizedException("Invalid bootstrap secret")

        validate_password_strength(password)

        if await self._rbac_repo.any_admin_has_role(SUPER_ADMIN_ROLE_NAME):
            raise ConflictException("A Super Admin already exists; bootstrap is disabled")

        role = await self._rbac_repo.get_role_by_name(SUPER_ADMIN_ROLE_NAME)
        if role is None:
            raise ValidationException("SUPER_ADMIN role is not seeded — run migrations")

        email = self._settings.admin_bootstrap_email
        admin_user = await self._admin_user_repo.get_by_email(email)
        if admin_user is None:
            admin_user = AdminUser(
                email=email, name=name, password_hash=hash_password(password), is_active=True
            )
            await self._admin_user_repo.save(admin_user)

        await self._rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)
        await self._audit_log_repo.record(
            admin_user_id=admin_user.id,
            action="admin.bootstrap_super_admin",
            target_type="admin_user",
            target_id=str(admin_user.id),
        )
        return admin_user

    def _issue_tokens(self, *, admin_id: uuid.UUID, session_id: uuid.UUID) -> TokenPair:
        access_token = create_access_token(
            subject=str(admin_id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            expires_minutes=self._settings.access_token_expire_minutes,
            session_id=str(session_id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
        )
        refresh_token = create_refresh_token(
            subject=str(admin_id),
            secret_key=self._settings.jwt_secret_key,
            algorithm=self._settings.jwt_algorithm,
            expires_days=self._settings.refresh_token_expire_days,
            session_id=str(session_id),
            issuer=self._settings.jwt_issuer,
            audience=self._settings.jwt_audience,
        )
        return TokenPair(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=self._settings.access_token_expire_minutes * 60,
        )

    async def login(self, *, email: str, password: str) -> tuple[AdminUser, TokenPair]:
        admin_user = await self._admin_user_repo.get_by_email(email)
        # Always verify against *something* — a real hash if the account
        # exists, the fixed dummy hash otherwise — so Argon2's cost is paid
        # on every attempt regardless of whether `email` is real. See
        # `_DUMMY_PASSWORD_HASH`'s comment.
        password_hash = admin_user.password_hash if admin_user is not None else _DUMMY_PASSWORD_HASH
        password_valid = verify_password(password, password_hash)
        if admin_user is None or not admin_user.is_active or not password_valid:
            raise UnauthorizedException("Invalid email or password")

        if admin_user.password_reset_required:
            # Checked only AFTER confirming the presented credentials are
            # actually correct — an unauthenticated attacker who doesn't
            # know the password must never learn "this account requires a
            # reset" before proving they know the current password.
            raise ValidationException(
                "Password reset required before login. Use the password reset flow to continue."
            )

        admin_user.last_login_at = datetime.now(timezone.utc)
        await self._admin_user_repo.save(admin_user)

        session_id = uuid.uuid4()
        tokens = self._issue_tokens(admin_id=admin_user.id, session_id=session_id)
        await self._session_repo.create(
            session_id=session_id,
            admin_user_id=admin_user.id,
            refresh_token_hash=hash_refresh_token(tokens.refresh_token),
            expires_at=datetime.now(timezone.utc) + timedelta(days=self._settings.refresh_token_expire_days),
        )

        await self._audit_log_repo.record(
            admin_user_id=admin_user.id,
            action="admin.login",
            target_type="admin_user",
            target_id=str(admin_user.id),
        )
        return admin_user, tokens

    async def refresh(self, *, raw_refresh_token: str) -> TokenPair:
        try:
            payload = decode_token(
                raw_refresh_token,
                secret_key=self._settings.jwt_secret_key,
                algorithm=self._settings.jwt_algorithm,
                issuer=self._settings.jwt_issuer,
                audience=self._settings.jwt_audience,
            )
        except pyjwt.PyJWTError as exc:
            raise UnauthorizedException("Invalid or expired refresh token") from exc

        if payload.type != TokenType.REFRESH or payload.sid is None:
            raise UnauthorizedException("Invalid refresh token")

        session_record: AdminSession | None = await self._session_repo.get_by_id(uuid.UUID(payload.sid))
        if session_record is None or session_record.revoked_at is not None:
            raise UnauthorizedException("Session has been revoked")

        presented_hash = hash_refresh_token(raw_refresh_token)
        if presented_hash != session_record.refresh_token_hash:
            # This exact token was already rotated out (or never valid) —
            # either a bug or a stolen/replayed token. Revoke the whole
            # session defensively rather than silently rejecting, same
            # reasoning as auth-service's identical check.
            await self._session_repo.revoke(session_record)
            logger.warning(
                "admin.refresh_token_reuse_detected", extra={"session_id": payload.sid}
            )
            raise UnauthorizedException("Refresh token reuse detected; session revoked")

        if session_record.expires_at < datetime.now(timezone.utc):
            raise UnauthorizedException("Refresh token has expired")

        admin_user = await self._admin_user_repo.get_by_id(session_record.admin_user_id)
        if admin_user is None or not admin_user.is_active:
            raise UnauthorizedException("Account is no longer active")

        tokens = self._issue_tokens(admin_id=admin_user.id, session_id=session_record.id)
        await self._session_repo.rotate(
            session_record,
            new_refresh_token_hash=hash_refresh_token(tokens.refresh_token),
            new_expires_at=datetime.now(timezone.utc) + timedelta(days=self._settings.refresh_token_expire_days),
        )
        return tokens

    async def logout(self, *, session_id: uuid.UUID) -> None:
        """Idempotent: revoking an already-revoked or unknown session is not an error."""
        session_record = await self._session_repo.get_by_id(session_id)
        if session_record is not None and session_record.revoked_at is None:
            await self._session_repo.revoke(session_record)
