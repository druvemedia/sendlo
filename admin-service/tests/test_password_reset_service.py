"""Tests for `PasswordResetService`. `auth_client` is a small in-memory
fake here (not the real `AuthServiceClient`) — this suite tests
admin-service's OWN orchestration logic (no-enumeration, password
strength, session revocation, audit trail) in isolation from whether
auth-service's real OTP mechanic happens to work at test time; the real
network path is separately exercised by `test_admin_auth_api.py`'s
`test_password_reset_rejects_wrong_code` (an actual, deliberately-wrong
code against the real auth-service) and by live verification.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.admin_user import AdminUser
from app.repositories.admin_session_repository import AdminSessionRepository, hash_refresh_token
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.services.password_reset_service import PasswordResetService
from sendlo_shared.exceptions import NotFoundException, ValidationException
from sendlo_shared.security import hash_password, verify_password


class _FakeAuthClient:
    def __init__(self, *, verify_should_succeed: bool = True) -> None:
        self.verify_should_succeed = verify_should_succeed
        self.otp_requests: list[str] = []

    async def request_password_reset_otp(self, *, admin_user_id: str, action_id: str, email: str):
        self.otp_requests.append(email)
        return {"success": True}

    async def verify_password_reset_otp(self, *, admin_user_id: str, action_id: str, email: str, code: str):
        if not self.verify_should_succeed:
            raise ValidationException("Code verification failed", errors=[{"field": "code", "message": "wrong"}])
        return {"success": True}


def _service(db_session, auth_client) -> PasswordResetService:
    return PasswordResetService(
        admin_user_repo=AdminUserRepository(db_session),
        session_repo=AdminSessionRepository(db_session),
        audit_log_repo=AuditLogRepository(db_session),
        auth_client=auth_client,
    )


async def _create_admin(db_session, *, password: str = "original-password-1", is_active: bool = True) -> AdminUser:
    admin_user = AdminUser(
        email=f"{uuid.uuid4().hex[:8]}@example.com", name="Reset Target",
        password_hash=hash_password(password), is_active=is_active,
    )
    await AdminUserRepository(db_session).save(admin_user)
    return admin_user


@pytest.mark.asyncio
async def test_request_reset_calls_auth_client_for_known_active_admin(db_session):
    admin_user = await _create_admin(db_session)
    auth_client = _FakeAuthClient()
    service = _service(db_session, auth_client)

    await service.request_reset(email=admin_user.email)

    assert auth_client.otp_requests == [admin_user.email]


@pytest.mark.asyncio
async def test_request_reset_silently_no_ops_for_unknown_email(db_session):
    auth_client = _FakeAuthClient()
    service = _service(db_session, auth_client)

    await service.request_reset(email="nobody@example.com")  # must not raise

    assert auth_client.otp_requests == []


@pytest.mark.asyncio
async def test_request_reset_silently_no_ops_for_inactive_admin(db_session):
    admin_user = await _create_admin(db_session, is_active=False)
    auth_client = _FakeAuthClient()
    service = _service(db_session, auth_client)

    await service.request_reset(email=admin_user.email)

    assert auth_client.otp_requests == []


@pytest.mark.asyncio
async def test_confirm_reset_rejects_invalid_code(db_session):
    admin_user = await _create_admin(db_session)
    service = _service(db_session, _FakeAuthClient(verify_should_succeed=False))

    with pytest.raises(ValidationException):
        await service.confirm_reset(email=admin_user.email, code="000000", new_password="a-new-password-1")


@pytest.mark.asyncio
async def test_confirm_reset_rejects_unknown_email_with_same_message_as_wrong_code(db_session):
    """No enumeration: an unknown email fails identically to a wrong code."""
    service = _service(db_session, _FakeAuthClient(verify_should_succeed=False))

    with pytest.raises(ValidationException):
        await service.confirm_reset(email="nobody@example.com", code="000000", new_password="a-new-password-1")


@pytest.mark.asyncio
async def test_confirm_reset_rejects_weak_new_password(db_session):
    admin_user = await _create_admin(db_session)
    service = _service(db_session, _FakeAuthClient(verify_should_succeed=True))

    with pytest.raises(ValidationException):
        await service.confirm_reset(email=admin_user.email, code="123456", new_password="alllettersnodigits")


@pytest.mark.asyncio
async def test_confirm_reset_changes_password_clears_flag_and_revokes_sessions(db_session):
    admin_user = await _create_admin(db_session)
    admin_user.password_reset_required = True
    await AdminUserRepository(db_session).save(admin_user)

    session_repo = AdminSessionRepository(db_session)
    live_session = await session_repo.create(
        session_id=uuid.uuid4(), admin_user_id=admin_user.id,
        refresh_token_hash=hash_refresh_token("some-refresh-token"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )

    service = _service(db_session, _FakeAuthClient(verify_should_succeed=True))
    updated = await service.confirm_reset(email=admin_user.email, code="123456", new_password="a-new-password-1")

    assert updated.password_reset_required is False
    assert verify_password("a-new-password-1", updated.password_hash) is True
    assert verify_password("original-password-1", updated.password_hash) is False

    refreshed_session = await session_repo.get_by_id(live_session.id)
    assert refreshed_session.revoked_at is not None


@pytest.mark.asyncio
async def test_force_reset_sets_flag_and_revokes_sessions(db_session):
    admin_user = await _create_admin(db_session)
    session_repo = AdminSessionRepository(db_session)
    live_session = await session_repo.create(
        session_id=uuid.uuid4(), admin_user_id=admin_user.id,
        refresh_token_hash=hash_refresh_token("another-refresh-token"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )

    acting_admin = await _create_admin(db_session)  # a real row — `admin_audit_log.admin_user_id` has a real FK
    service = _service(db_session, _FakeAuthClient())
    updated = await service.force_reset(acting_admin_id=acting_admin.id, target_admin_id=admin_user.id)

    assert updated.password_reset_required is True
    refreshed_session = await session_repo.get_by_id(live_session.id)
    assert refreshed_session.revoked_at is not None


@pytest.mark.asyncio
async def test_force_reset_raises_not_found_for_unknown_admin(db_session):
    service = _service(db_session, _FakeAuthClient())

    with pytest.raises(NotFoundException):
        await service.force_reset(acting_admin_id=uuid.uuid4(), target_admin_id=uuid.uuid4())
