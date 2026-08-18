"""`DeviceTokenService` — the creator-facing ownership boundary for
device-token registration/removal (plan §12, Gate 5). Cross-user isolation
isn't a separate code path to test here — every method takes `user_id`
and threads it straight to the repository's own `user_id`-scoped upsert
key/query, mirroring `NotificationPreferenceService`/`InAppNotification
Service`'s identical discipline."""

import uuid

import pytest

from app.models.enums import Platform
from app.repositories.device_token_repository import DeviceTokenRepository
from app.services.device_token_service import DeviceTokenService
from sendlo_shared.exceptions import NotFoundException

pytestmark = pytest.mark.asyncio


def _service(db_session) -> DeviceTokenService:
    return DeviceTokenService(device_token_repo=DeviceTokenRepository(db_session))


async def test_register_creates_a_device_token(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()

    token = await service.register(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "abc"}
    )

    assert token.user_id == user_id
    assert token.is_valid is True


async def test_register_twice_for_the_same_device_upserts(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()

    first = await service.register(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "old"}
    )
    second = await service.register(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "new"}
    )

    assert second.id == first.id
    assert second.credential == {"device_token": "new"}


async def test_unregister_removes_own_token(db_session):
    service = _service(db_session)
    user_id = uuid.uuid4()
    token = await service.register(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "abc"}
    )

    await service.unregister(user_id=user_id, device_token_id=token.id)

    assert await DeviceTokenRepository(db_session).get_by_id(token.id) is None


async def test_unregister_rejects_another_users_token(db_session):
    service = _service(db_session)
    owner, attacker = uuid.uuid4(), uuid.uuid4()
    token = await service.register(
        user_id=owner, platform=Platform.IOS, device_id="device-1", credential={"device_token": "abc"}
    )

    with pytest.raises(NotFoundException):
        await service.unregister(user_id=attacker, device_token_id=token.id)

    assert await DeviceTokenRepository(db_session).get_by_id(token.id) is not None  # untouched


async def test_unregister_unknown_id_raises_not_found(db_session):
    service = _service(db_session)
    with pytest.raises(NotFoundException):
        await service.unregister(user_id=uuid.uuid4(), device_token_id=uuid.uuid4())
