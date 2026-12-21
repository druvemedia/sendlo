"""Service-layer tests for `AdminUserService` — the admin-driven user
lifecycle (Admin Control Plane project). Run against the real (migrated)
`auth` schema, mirroring `test_auth_service.py`'s conventions.
"""

import uuid

import pytest

from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.admin_user_service import AdminUserService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException

pytestmark = pytest.mark.asyncio


def _unique_email() -> str:
    return f"admin-lc-{uuid.uuid4().hex[:10]}@example.com"


def _service(db_session) -> AdminUserService:
    return AdminUserService(
        user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session),
        event_publisher=None,
    )


async def _make_user(db_session, *, is_active: bool = True, **overrides):
    users = UserRepository(db_session)
    user = await users.create_verified_user(
        name=overrides.pop("name", "Test User"), email=overrides.pop("email", _unique_email()), **overrides
    )
    if not is_active:
        await users.set_active(user, is_active=False)
    return user


async def _make_session(db_session, user_id):
    from app.repositories.session_repository import hash_refresh_token
    from datetime import datetime, timedelta, timezone

    return await SessionRepository(db_session).create(
        session_id=uuid.uuid4(),
        user_id=user_id,
        refresh_token_hash=hash_refresh_token(f"raw-{uuid.uuid4().hex}"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        login_method="PHONE_OTP",
    )


# ---------------------------------------------------------------------
# get_user
# ---------------------------------------------------------------------
async def test_get_user_raises_not_found_for_unknown_id(db_session):
    with pytest.raises(NotFoundException):
        await _service(db_session).get_user(uuid.uuid4())


# ---------------------------------------------------------------------
# update_profile
# ---------------------------------------------------------------------
async def test_update_profile_valid_name_and_phone(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)

    updated = await service.update_profile(user_id=user.id, name="New Name", phone="+919845550001")

    assert updated.name == "New Name"
    assert updated.phone == "+919845550001"
    # Admin-set phone is not OTP-verified — must not silently claim it is.
    assert updated.phone_verified_at is None


async def test_update_profile_keeps_the_only_credential_of_an_account(db_session):
    """No email yet: an unverified replacement number would lock the user out."""
    service = _service(db_session)
    user = await _make_user(db_session, email=None, phone="+919845550011")
    for phone in ("+919845550012", "+919845550011"):  # saving the same number un-verifies it too
        with pytest.raises(ValidationException):
            await service.update_profile(user_id=user.id, phone=phone)
    assert (user.phone, user.phone_verified_at is not None) == ("+919845550011", True)
    await service.update_profile(user_id=user.id, name="New")

    await UserRepository(db_session).update_email(user, new_email=_unique_email())
    assert (await service.update_profile(user_id=user.id, phone="+919845550012")).phone == "+919845550012"


async def test_update_profile_rejects_empty_name(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)

    with pytest.raises(ValidationException):
        await service.update_profile(user_id=user.id, name="   ")


async def test_update_profile_rejects_duplicate_phone(db_session):
    other = await _make_user(db_session, phone="+919845559999")
    user = await _make_user(db_session)
    service = _service(db_session)

    with pytest.raises(ConflictException):
        await service.update_profile(user_id=user.id, phone="+919845559999")


async def test_update_profile_raises_not_found_for_unknown_user(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.update_profile(user_id=uuid.uuid4(), name="X")


async def test_update_profile_requires_at_least_one_field(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.update_profile(user_id=user.id)


# ---------------------------------------------------------------------
# Suspend / activate
# ---------------------------------------------------------------------
async def test_suspend_active_user_revokes_sessions(db_session):
    user = await _make_user(db_session)
    session = await _make_session(db_session, user.id)
    service = _service(db_session)

    suspended = await service.set_active(user_id=user.id, is_active=False, reason="ToS violation")

    assert suspended.is_active is False
    reloaded_session = await SessionRepository(db_session).get_by_id(session.id)
    assert reloaded_session.revoked_at is not None


async def test_suspend_already_suspended_user_raises_conflict(db_session):
    user = await _make_user(db_session, is_active=False)
    service = _service(db_session)

    with pytest.raises(ConflictException):
        await service.set_active(user_id=user.id, is_active=False)


async def test_activate_already_active_user_raises_conflict(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)

    with pytest.raises(ConflictException):
        await service.set_active(user_id=user.id, is_active=True)


async def test_activate_suspended_user_does_not_revive_sessions(db_session):
    user = await _make_user(db_session)
    session = await _make_session(db_session, user.id)
    service = _service(db_session)

    await service.set_active(user_id=user.id, is_active=False)
    reactivated = await service.set_active(user_id=user.id, is_active=True)

    assert reactivated.is_active is True
    # The session revoked at suspend time must stay revoked — restoring
    # access is not the same as reviving old sessions.
    reloaded_session = await SessionRepository(db_session).get_by_id(session.id)
    assert reloaded_session.revoked_at is not None


async def test_set_active_on_deleted_user_raises_conflict(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    await service.soft_delete(user_id=user.id, reason="fraud")

    with pytest.raises(ConflictException):
        await service.set_active(user_id=user.id, is_active=True)


async def test_set_active_raises_not_found_for_unknown_user(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.set_active(user_id=uuid.uuid4(), is_active=False)


# ---------------------------------------------------------------------
# Soft delete / restore
# ---------------------------------------------------------------------
async def test_soft_delete_active_user_revokes_sessions_and_deactivates(db_session):
    user = await _make_user(db_session)
    session = await _make_session(db_session, user.id)
    service = _service(db_session)

    deleted = await service.soft_delete(user_id=user.id, reason="user requested deletion")

    assert deleted.deleted_at is not None
    assert deleted.is_active is False
    reloaded_session = await SessionRepository(db_session).get_by_id(session.id)
    assert reloaded_session.revoked_at is not None


async def test_soft_delete_requires_a_reason(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    with pytest.raises(ValidationException):
        await service.soft_delete(user_id=user.id, reason="")


async def test_soft_delete_already_deleted_user_raises_conflict(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    await service.soft_delete(user_id=user.id, reason="first")

    with pytest.raises(ConflictException):
        await service.soft_delete(user_id=user.id, reason="second")


async def test_deleted_user_excluded_from_default_lookups(db_session):
    user = await _make_user(db_session)
    users = UserRepository(db_session)
    service = _service(db_session)
    await service.soft_delete(user_id=user.id, reason="gone")

    assert await users.get_by_id(user.id) is None  # default excludes deleted
    assert await users.get_by_id(user.id, include_deleted=True) is not None  # admin can still see it


async def test_restore_deleted_user_reactivates(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    await service.soft_delete(user_id=user.id, reason="gone")

    restored = await service.restore(user_id=user.id)

    assert restored.deleted_at is None
    assert restored.is_active is True


async def test_restore_does_not_revive_sessions_active_before_deletion(db_session):
    user = await _make_user(db_session)
    session = await _make_session(db_session, user.id)
    service = _service(db_session)
    await service.soft_delete(user_id=user.id, reason="gone")

    await service.restore(user_id=user.id)

    reloaded_session = await SessionRepository(db_session).get_by_id(session.id)
    assert reloaded_session.revoked_at is not None  # still revoked — fresh auth required


async def test_restore_a_never_deleted_user_raises_conflict(db_session):
    user = await _make_user(db_session)
    service = _service(db_session)
    with pytest.raises(ConflictException):
        await service.restore(user_id=user.id)


async def test_restore_raises_not_found_for_unknown_user(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.restore(user_id=uuid.uuid4())
