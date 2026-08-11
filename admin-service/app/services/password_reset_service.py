"""Self-service and Super-Admin-initiated password reset for `AdminUser`.

Admin identity, `password_hash`, and session revocation all stay owned by
admin-service. Auth-service is used only for the OTP mechanic (see
`app/clients/auth_service_client.py`) and never learns anything about
admin identity beyond a raw email string — Admin Panel Phase 1.1
hardening, Phase 4.
"""

import uuid

from app.clients.auth_service_client import AuthServiceClient
from app.models.admin_user import AdminUser
from app.repositories.admin_session_repository import AdminSessionRepository
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import NotFoundException, ValidationException
from sendlo_shared.security import hash_password
from sendlo_shared.validators.password import validate_password_strength


class PasswordResetService:
    def __init__(
        self,
        *,
        admin_user_repo: AdminUserRepository,
        session_repo: AdminSessionRepository,
        audit_log_repo: AuditLogRepository,
        auth_client: AuthServiceClient,
    ) -> None:
        self._admin_user_repo = admin_user_repo
        self._session_repo = session_repo
        self._audit_log_repo = audit_log_repo
        self._auth_client = auth_client

    async def request_reset(self, *, email: str) -> None:
        """No-enumeration: silently no-ops for an unknown or inactive
        email, same behavior as auth-service's own `forgot_password`."""
        admin_user = await self._admin_user_repo.get_by_email(email)
        if admin_user is None or not admin_user.is_active:
            return
        await self._auth_client.request_password_reset_otp(
            admin_user_id=str(admin_user.id), action_id=str(uuid.uuid4()), email=email
        )

    async def confirm_reset(self, *, email: str, code: str, new_password: str) -> AdminUser:
        admin_user = await self._admin_user_repo.get_by_email(email)
        if admin_user is None or not admin_user.is_active:
            # Same message as a genuinely wrong code — no enumeration.
            raise ValidationException("Invalid or expired verification code")

        try:
            await self._auth_client.verify_password_reset_otp(
                admin_user_id=str(admin_user.id), action_id=str(uuid.uuid4()), email=email, code=code
            )
        except ValidationException as exc:
            # Only the specific "code was wrong/expired" case is
            # re-messaged — anything else (auth-service unreachable, etc.)
            # propagates as its own distinct exception, so an outage never
            # gets misreported as "wrong code."
            raise ValidationException("Invalid or expired verification code") from exc

        validate_password_strength(new_password)

        admin_user.password_hash = hash_password(new_password)
        admin_user.password_reset_required = False
        await self._admin_user_repo.save(admin_user)
        await self._session_repo.revoke_all_for_admin(admin_user.id)

        await self._audit_log_repo.record(
            admin_user_id=admin_user.id,
            action="admin.password_reset",
            target_type="admin_user",
            target_id=str(admin_user.id),
            payload={"method": "self_service"},
        )
        return admin_user

    async def force_reset(self, *, acting_admin_id: uuid.UUID, target_admin_id: uuid.UUID) -> AdminUser:
        """Super-Admin-initiated (`admins.manage`-gated at the route layer):
        flips `password_reset_required` and revokes every existing session
        for the target immediately — a forced reset implies the acting
        admin no longer trusts the target's current sessions, so this
        doesn't wait for the target to actually complete the reset flow."""
        admin_user = await self._admin_user_repo.get_by_id(target_admin_id)
        if admin_user is None:
            raise NotFoundException("Admin not found")

        admin_user.password_reset_required = True
        await self._admin_user_repo.save(admin_user)
        await self._session_repo.revoke_all_for_admin(admin_user.id)

        await self._audit_log_repo.record(
            admin_user_id=acting_admin_id,
            action="admin.force_password_reset",
            target_type="admin_user",
            target_id=str(admin_user.id),
        )
        return admin_user
