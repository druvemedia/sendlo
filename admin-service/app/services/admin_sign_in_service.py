"""Admin sign-in with a code sent to a verified mobile number.

admin-service owns admin identity and decides who may sign in; auth-service
only generates, sends and checks the codes (`/internal/otp/*`), on channels
no creator-facing flow can reach.

Enrolment sets an admin's number the first time, or after a Super Admin reset
their sign-in: a code to the admin's email, then one to the number. It works
only while no verified number is set, so access to the mailbox alone never
gets past a number that is already enrolled.

Nobody is told why they cannot sign in: an identifier that may not is sent
through the same calls with `deliver=False` and gets the same answers.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from app.clients.auth_service_client import AuthServiceClient
from app.models.admin_user import AdminUser
from app.repositories.admin_session_repository import AdminSessionRepository
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.services.admin_auth_service import AdminAuthService, TokenPair
from sendlo_shared.exceptions import (
    ConflictException,
    NotFoundException,
    RateLimitException,
    UnauthorizedException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.redis.one_time_session import OneTimeSessionStore
from sendlo_shared.validators import normalize_email, normalize_phone

logger = get_logger("admin-service.admin_sign_in_service")

_REJECTED = "Invalid or expired verification code"
# Audit context for requests that match no admin.
_NO_ADMIN = str(uuid.UUID(int=0))


def _may_sign_in(admin: AdminUser | None) -> bool:
    return admin is not None and admin.is_active and admin.phone_verified_at is not None


def _may_enroll(admin: AdminUser | None) -> bool:
    return admin is not None and admin.is_active and admin.phone_verified_at is None


class AdminSignInService:
    def __init__(
        self,
        *,
        admin_user_repo: AdminUserRepository,
        session_repo: AdminSessionRepository,
        audit_log_repo: AuditLogRepository,
        auth_service: AdminAuthService,
        auth_client: AuthServiceClient,
        enrollments: OneTimeSessionStore,
    ) -> None:
        self._admins = admin_user_repo
        self._sessions = session_repo
        self._audit = audit_log_repo
        self._auth = auth_service
        self._client = auth_client
        self._enrollments = enrollments

    async def _send(
        self, *, channel: str, identifier: str, admin: AdminUser | None, deliver: bool, ip_address: str | None
    ) -> None:
        try:
            await self._client.request_otp(
                admin_user_id=str(admin.id) if admin else _NO_ADMIN, action_id=str(uuid.uuid4()),
                channel=channel, identifier=identifier, deliver=deliver, ip_address=ip_address,
            )
        except RateLimitException:
            raise RateLimitException("Please wait before requesting another code") from None

    async def _check(self, *, channel: str, identifier: str, admin: AdminUser | None, code: str) -> None:
        """An outage propagates as itself; only a rejected code becomes 401."""
        try:
            await self._client.verify_otp(
                admin_user_id=str(admin.id) if admin else _NO_ADMIN, action_id=str(uuid.uuid4()),
                channel=channel, identifier=identifier, code=code,
            )
        except ValidationException as exc:
            logger.warning("admin.code_rejected", extra={"channel": channel})
            raise UnauthorizedException(_REJECTED, errors=exc.errors) from None

    # ------------------------------------------------------------------
    # Sign-in
    # ------------------------------------------------------------------
    async def request_code(self, *, phone: str, ip_address: str | None) -> None:
        normalized = normalize_phone(phone)
        admin = await self._admins.get_by_phone(normalized)
        await self._send(
            channel="admin_phone", identifier=normalized, admin=admin,
            deliver=_may_sign_in(admin), ip_address=ip_address,
        )

    async def verify_code(self, *, phone: str, code: str) -> tuple[AdminUser, TokenPair]:
        normalized = normalize_phone(phone)
        admin = await self._admins.get_by_phone(normalized)
        await self._check(channel="admin_phone", identifier=normalized, admin=admin, code=code)
        if not _may_sign_in(admin):
            raise UnauthorizedException(_REJECTED)
        return admin, await self._auth.start_session(admin)

    # ------------------------------------------------------------------
    # Enrolment
    # ------------------------------------------------------------------
    async def enroll_request(self, *, email: str, ip_address: str | None) -> None:
        normalized = normalize_email(email)
        admin = await self._admins.get_by_email(normalized)
        await self._send(
            channel="admin_email", identifier=normalized, admin=admin,
            deliver=_may_enroll(admin), ip_address=ip_address,
        )

    async def enroll_verify(self, *, email: str, code: str) -> str:
        normalized = normalize_email(email)
        admin = await self._admins.get_by_email(normalized)
        await self._check(channel="admin_email", identifier=normalized, admin=admin, code=code)
        if not _may_enroll(admin):
            raise UnauthorizedException(_REJECTED)
        return await self._enrollments.create({"admin_user_id": str(admin.id), "phone": None})

    async def _enrolling_admin(self, enrollment: dict) -> AdminUser:
        admin = await self._admins.get_by_id(uuid.UUID(enrollment["admin_user_id"]))
        if not _may_enroll(admin):
            raise UnauthorizedException(_REJECTED)
        return admin

    async def enroll_phone_request(self, *, enrollment_token: str, phone: str, ip_address: str | None) -> None:
        normalized = normalize_phone(phone)
        admin = await self._enrolling_admin(await self._enrollments.get(enrollment_token))
        await self._send(
            channel="admin_phone", identifier=normalized, admin=admin, deliver=True, ip_address=ip_address
        )
        await self._enrollments.update(enrollment_token, phone=normalized)

    async def enroll_phone_verify(self, *, enrollment_token: str, code: str) -> tuple[AdminUser, TokenPair]:
        enrollment = await self._enrollments.get(enrollment_token)
        admin = await self._enrolling_admin(enrollment)
        phone = enrollment["phone"]
        if phone is None:
            raise ValidationException("Enter your mobile number first")
        await self._check(channel="admin_phone", identifier=phone, admin=admin, code=code)

        if await self._admins.get_by_phone(phone) not in (None, admin):
            raise ConflictException("This mobile number is already used by another admin")
        admin.phone = phone
        admin.phone_verified_at = datetime.now(timezone.utc)
        try:
            await self._admins.save(admin)
        except IntegrityError as exc:  # lost a race for the same number
            raise ConflictException("This mobile number is already used by another admin") from exc
        await self._enrollments.consume(enrollment_token)

        await self._sessions.revoke_all_for_admin(admin.id)
        await self._audit.record(
            admin_user_id=admin.id, action="admin.phone_enrolled", target_type="admin_user", target_id=str(admin.id)
        )
        return admin, await self._auth.start_session(admin)

    # ------------------------------------------------------------------
    # Super Admin
    # ------------------------------------------------------------------
    async def reset_sign_in(self, *, acting_admin_id: uuid.UUID, target_admin_id: uuid.UUID) -> AdminUser:
        """For a lost number or a distrusted admin: removes the number and
        signs them out everywhere. They must enrol again."""
        admin = await self._admins.get_by_id(target_admin_id)
        if admin is None:
            raise NotFoundException("Admin not found")
        admin.phone = None
        admin.phone_verified_at = None
        await self._admins.save(admin)
        await self._sessions.revoke_all_for_admin(admin.id)
        await self._audit.record(
            admin_user_id=acting_admin_id, action="admin.reset_sign_in", target_type="admin_user",
            target_id=str(admin.id),
        )
        return admin
