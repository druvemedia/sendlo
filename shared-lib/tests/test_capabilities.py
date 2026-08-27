"""Unit tests for `check_account_capability`/`check_instagram_capability`
against real Redis — every ordered failure branch, missing-cache-entry
fail-closed default, and the fully-satisfied pass.
"""

import uuid

import pytest
import pytest_asyncio

from sendlo_shared.cache import (
    CapabilityCacheEntry,
    InstagramStatusCacheEntry,
    capability_cache_key,
    instagram_status_cache_key,
)
from sendlo_shared.capabilities import (
    CapabilityDeniedException,
    build_capability_dependency,
    check_account_capability,
    check_instagram_capability,
)
from sendlo_shared.redis import RedisClient

from redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_user_id() -> str:
    return str(uuid.uuid4())


async def _seed_capability(redis_client, user_id, **overrides) -> None:
    defaults = dict(email_verified=True, phone_verified=True, has_credential=True)
    defaults.update(overrides)
    await redis_client.set_json(capability_cache_key(user_id), CapabilityCacheEntry(**defaults).model_dump())


async def _seed_instagram(redis_client, user_id, **overrides) -> None:
    defaults = dict(connected=True, token_expired=False)
    defaults.update(overrides)
    await redis_client.set_json(
        instagram_status_cache_key(user_id), InstagramStatusCacheEntry(**defaults).model_dump()
    )


@pytest.mark.asyncio
async def test_check_account_capability_missing_entry_denies_email_first(redis_client):
    user_id = _unique_user_id()
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_account_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "EMAIL_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_check_account_capability_email_verified_denies_phone_next(redis_client):
    user_id = _unique_user_id()
    await _seed_capability(redis_client, user_id, email_verified=True, phone_verified=False, has_credential=False)
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_account_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "PHONE_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_check_account_capability_email_and_phone_denies_credential_next(redis_client):
    user_id = _unique_user_id()
    await _seed_capability(redis_client, user_id, email_verified=True, phone_verified=True, has_credential=False)
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_account_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "PASSWORD_NOT_SET"


@pytest.mark.asyncio
async def test_check_account_capability_fully_satisfied_passes(redis_client):
    user_id = _unique_user_id()
    await _seed_capability(redis_client, user_id)
    await check_account_capability(redis_client, user_id)  # must not raise


@pytest.mark.asyncio
async def test_check_instagram_capability_missing_entry_denies_not_connected(redis_client):
    user_id = _unique_user_id()
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_instagram_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "INSTAGRAM_NOT_CONNECTED"


@pytest.mark.asyncio
async def test_check_instagram_capability_not_connected_denies(redis_client):
    user_id = _unique_user_id()
    await _seed_instagram(redis_client, user_id, connected=False, token_expired=False)
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_instagram_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "INSTAGRAM_NOT_CONNECTED"


@pytest.mark.asyncio
async def test_check_instagram_capability_expired_token_requires_reconnect(redis_client):
    user_id = _unique_user_id()
    await _seed_instagram(redis_client, user_id, connected=True, token_expired=True)
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await check_instagram_capability(redis_client, user_id)
    assert exc_info.value.errors[0]["code"] == "INSTAGRAM_RECONNECT_REQUIRED"


@pytest.mark.asyncio
async def test_check_instagram_capability_fully_connected_passes(redis_client):
    user_id = _unique_user_id()
    await _seed_instagram(redis_client, user_id)
    await check_instagram_capability(redis_client, user_id)  # must not raise


@pytest.mark.asyncio
async def test_build_capability_dependency_enforces_both_checks(redis_client):
    user_id = _unique_user_id()

    async def fake_get_current_user_id():
        return user_id

    require_capability = build_capability_dependency(
        get_current_user_id=fake_get_current_user_id, redis_client=redis_client, require_instagram=True
    )

    with pytest.raises(CapabilityDeniedException) as exc_info:
        await require_capability(user_id=await fake_get_current_user_id())
    assert exc_info.value.errors[0]["code"] == "EMAIL_NOT_VERIFIED"

    await _seed_capability(redis_client, user_id)
    with pytest.raises(CapabilityDeniedException) as exc_info:
        await require_capability(user_id=await fake_get_current_user_id())
    assert exc_info.value.errors[0]["code"] == "INSTAGRAM_NOT_CONNECTED"

    await _seed_instagram(redis_client, user_id)
    result = await require_capability(user_id=await fake_get_current_user_id())
    assert result == user_id


@pytest.mark.asyncio
async def test_build_capability_dependency_skips_instagram_when_not_required(redis_client):
    user_id = _unique_user_id()
    await _seed_capability(redis_client, user_id)

    async def fake_get_current_user_id():
        return user_id

    require_capability = build_capability_dependency(
        get_current_user_id=fake_get_current_user_id, redis_client=redis_client, require_instagram=False
    )

    result = await require_capability(user_id=await fake_get_current_user_id())
    assert result == user_id
