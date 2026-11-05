"""Sendlo V1.1.3 — auth-service avatar-object cleanup (saga step
`auth-service:avatar-object`) against REAL local MinIO, plus the identity
purge now cleaning avatars on the manual hard-delete path too.

Real Postgres via `db_session` (rolled back) + the real avatars bucket.
Every object a test creates is removed afterwards."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.external_clients import avatar_purge_storage
from app.models.enums import AvatarSource, DeletionRequestChannel
from app.repositories.account_deletion_request_repository import AccountDeletionRequestRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_user_service import AdminUserService
from sendlo_shared.exceptions import ConflictException
from sendlo_shared.storage import StorageOperationError

pytestmark = pytest.mark.asyncio


async def _user(db_session):
    user = await UserRepository(db_session).create_verified_user(
        name="Avatar", email=f"del-avatar-{uuid.uuid4().hex[:10]}@example.com"
    )
    await UserRepository(db_session).update_avatar(
        user, url=f"http://localhost/avatars/{user.id}/current.webp", source=AvatarSource.UPLOADED
    )
    return user


async def _objects(user_id) -> list[str]:
    return await avatar_purge_storage.list_keys(prefix=f"{user_id}/")


async def _put(user_id, name):
    await avatar_purge_storage.ensure_bucket()
    await avatar_purge_storage.store(key=f"{user_id}/{name}", data=b"img", content_type="image/webp")


def _admin(db_session, storage=avatar_purge_storage) -> AdminUserService:
    return AdminUserService(
        user_repo=UserRepository(db_session), session_repo=SessionRepository(db_session), avatar_storage=storage
    )


async def _deleting_request(db_session, user):
    service = AccountDeletionService(
        request_repo=AccountDeletionRequestRepository(db_session), user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session), otp_service=None, deletion_sessions=None,
    )
    snapshot, _ = await service._create(user=user, channel=DeletionRequestChannel.APP, reason=None)
    await service.approve(request_id=snapshot.request.id, admin_id="sa")
    await db_session.execute(
        text(
            "UPDATE auth.account_deletion_requests SET requested_at = now() - interval '7 days', "
            "cancel_until = now(), deadline_at = now() + interval '7 days' WHERE id = :id"
        ),
        {"id": snapshot.request.id},
    )
    await service.mark_deleting(request_id=snapshot.request.id)
    return snapshot.request


async def test_avatar_step_deletes_current_and_orphaned_objects_only_for_that_user(db_session):
    user, bystander = await _user(db_session), await _user(db_session)
    for name in ("current.webp", "orphan-old-upload.webp"):
        await _put(user.id, name)
    await _put(bystander.id, "keep.webp")
    await _deleting_request(db_session, user)
    try:
        result = await _admin(db_session).purge_avatar_objects(user_id=user.id)
        assert result == {"avatar_objects_deleted": 2}
        assert await _objects(user.id) == []
        assert await _objects(bystander.id) == [f"{bystander.id}/keep.webp"]
        assert user.avatar_url is None
        assert (await _admin(db_session).purge_avatar_objects(user_id=user.id)) == {"avatar_objects_deleted": 0}
    finally:
        await avatar_purge_storage.delete_prefix_strict(prefix=f"{bystander.id}/")


async def test_avatar_step_refused_before_deleting_and_objects_survive(db_session):
    user = await _user(db_session)
    await _put(user.id, "current.webp")
    service = AccountDeletionService(
        request_repo=AccountDeletionRequestRepository(db_session), user_repo=UserRepository(db_session),
        session_repo=SessionRepository(db_session), otp_service=None, deletion_sessions=None,
    )
    await service._create(user=user, channel=DeletionRequestChannel.APP, reason=None)  # PENDING
    try:
        with pytest.raises(ConflictException):
            await _admin(db_session).purge_avatar_objects(user_id=user.id)
        assert await _objects(user.id) == [f"{user.id}/current.webp"]
    finally:
        await avatar_purge_storage.delete_prefix_strict(prefix=f"{user.id}/")


async def test_storage_failure_fails_the_step_instead_of_reporting_success(db_session):
    user = await _user(db_session)
    await _deleting_request(db_session, user)

    class _Broken:
        async def delete_prefix_strict(self, *, prefix):
            raise StorageOperationError("deleting objects failed in bucket avatars")

    with pytest.raises(StorageOperationError):
        await _admin(db_session, storage=_Broken()).purge_avatar_objects(user_id=user.id)
    assert user.avatar_url is not None  # nothing recorded as cleaned


async def test_manual_hard_delete_now_also_removes_avatar_objects(db_session):
    user = await _user(db_session)  # no deletion request: the manual admin path
    await _put(user.id, "current.webp")
    await _admin(db_session).hard_delete(user_id=user.id)
    assert await _objects(user.id) == []
    assert await UserRepository(db_session).get_by_id(user.id, include_deleted=True) is None


def test_avatar_route_requires_the_admin_service_credential():
    from app.main import app

    with TestClient(app) as client:
        assert client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/avatar-objects").status_code == 401
