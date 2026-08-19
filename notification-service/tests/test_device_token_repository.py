"""Integration tests for `DeviceTokenRepository` (plan §12, Gate 5) —
upsert-on-`(user_id, device_id)`, ownership-scoped reads/deletes, and the
`is_valid` filter `list_valid_for_user` relies on for the rules engine's
PUSH fan-out.
"""

import uuid

import pytest

from app.models.enums import Platform
from app.repositories.device_token_repository import DeviceTokenRepository

pytestmark = pytest.mark.asyncio


async def test_upsert_creates_a_new_row(db_session):
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()

    token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "abc"}
    )

    assert token.user_id == user_id
    assert token.platform == Platform.IOS
    assert token.is_valid is True


async def test_upsert_same_user_device_updates_in_place(db_session):
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()

    first = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "old"}
    )
    second = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "new"}
    )

    assert second.id == first.id  # same row, not a new one
    assert second.credential == {"device_token": "new"}


async def test_upsert_revalidates_a_previously_invalidated_token(db_session):
    """Re-registration presumes whatever staleness existed before is now
    fixed — plan §12's token-refresh case."""
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()
    token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "old"}
    )
    token.is_valid = False
    await repo.save(token)

    refreshed = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-1", credential={"device_token": "new"}
    )

    assert refreshed.is_valid is True


async def test_different_devices_for_same_user_are_independent_rows(db_session):
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()

    token_a = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-a", credential={"device_token": "a"}
    )
    token_b = await repo.upsert(
        user_id=user_id, platform=Platform.ANDROID, device_id="device-b", credential={"registration_token": "b"}
    )

    assert token_a.id != token_b.id
    valid = await repo.list_valid_for_user(user_id)
    assert {t.id for t in valid} == {token_a.id, token_b.id}


async def test_list_valid_for_user_excludes_invalidated_tokens(db_session):
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()
    valid_token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-valid", credential={"device_token": "v"}
    )
    invalid_token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-invalid", credential={"device_token": "i"}
    )
    invalid_token.is_valid = False
    await repo.save(invalid_token)

    valid = await repo.list_valid_for_user(user_id)

    assert [t.id for t in valid] == [valid_token.id]


async def test_list_valid_for_user_only_returns_own_tokens(db_session):
    repo = DeviceTokenRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.upsert(user_id=user_a, platform=Platform.IOS, device_id="d1", credential={"device_token": "a"})
    await repo.upsert(user_id=user_b, platform=Platform.IOS, device_id="d1", credential={"device_token": "b"})

    valid_a = await repo.list_valid_for_user(user_a)

    assert len(valid_a) == 1
    assert valid_a[0].user_id == user_a


async def test_get_by_id_for_user_returns_none_for_wrong_user(db_session):
    repo = DeviceTokenRepository(db_session)
    owner, attacker = uuid.uuid4(), uuid.uuid4()
    token = await repo.upsert(user_id=owner, platform=Platform.IOS, device_id="d1", credential={"device_token": "a"})

    assert await repo.get_by_id_for_user(device_token_id=token.id, user_id=owner) is not None
    assert await repo.get_by_id_for_user(device_token_id=token.id, user_id=attacker) is None


async def test_delete_for_user_removes_own_token_and_returns_true(db_session):
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()
    token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="d1", credential={"device_token": "a"}
    )

    deleted = await repo.delete_for_user(device_token_id=token.id, user_id=user_id)

    assert deleted is True
    assert await repo.get_by_id(token.id) is None


async def test_delete_for_user_rejects_another_users_token(db_session):
    repo = DeviceTokenRepository(db_session)
    owner, attacker = uuid.uuid4(), uuid.uuid4()
    token = await repo.upsert(user_id=owner, platform=Platform.IOS, device_id="d1", credential={"device_token": "a"})

    deleted = await repo.delete_for_user(device_token_id=token.id, user_id=attacker)

    assert deleted is False
    assert await repo.get_by_id(token.id) is not None  # untouched


async def test_list_all_for_user_includes_invalidated_tokens(db_session):
    """Gate 8 admin support view — unlike `list_valid_for_user`, this must
    surface invalidated tokens too (an admin diagnosing "why isn't this
    user getting push" needs to see them)."""
    repo = DeviceTokenRepository(db_session)
    user_id = uuid.uuid4()
    valid_token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-valid", credential={"device_token": "v"}
    )
    invalid_token = await repo.upsert(
        user_id=user_id, platform=Platform.IOS, device_id="device-invalid", credential={"device_token": "i"}
    )
    invalid_token.is_valid = False
    await repo.save(invalid_token)

    all_tokens = await repo.list_all_for_user(user_id)

    assert {t.id for t in all_tokens} == {valid_token.id, invalid_token.id}


async def test_list_all_for_user_only_returns_own_tokens(db_session):
    repo = DeviceTokenRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.upsert(user_id=user_a, platform=Platform.IOS, device_id="d1", credential={"device_token": "a"})
    await repo.upsert(user_id=user_b, platform=Platform.IOS, device_id="d1", credential={"device_token": "b"})

    all_for_a = await repo.list_all_for_user(user_a)

    assert len(all_for_a) == 1
    assert all_for_a[0].user_id == user_a


async def test_delete_all_for_user_removes_every_token_and_only_that_users(db_session):
    """Gate 9 hard-delete saga step — unlike `delete_for_user` (a single,
    creator-selected token), this removes EVERY token for the user."""
    repo = DeviceTokenRepository(db_session)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    await repo.upsert(user_id=user_a, platform=Platform.IOS, device_id="d1", credential={"device_token": "a1"})
    await repo.upsert(user_id=user_a, platform=Platform.ANDROID, device_id="d2", credential={"registration_token": "a2"})
    await repo.upsert(user_id=user_b, platform=Platform.IOS, device_id="d1", credential={"device_token": "b"})

    deleted = await repo.delete_all_for_user(user_a)

    assert deleted == 2
    assert await repo.list_all_for_user(user_a) == []
    assert len(await repo.list_all_for_user(user_b)) == 1


async def test_delete_all_for_user_is_a_safe_no_op_when_nothing_to_delete(db_session):
    repo = DeviceTokenRepository(db_session)
    assert await repo.delete_all_for_user(uuid.uuid4()) == 0
