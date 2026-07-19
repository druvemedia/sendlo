"""Tests for `CooldownManager`/`TriggerCounter` against real Redis (docker-compose)."""

import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.services.cooldown_manager import CooldownManager
from app.services.trigger_counter import TriggerCounter
from sendlo_shared.redis import RedisClient

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(get_settings().redis_url)
    yield client
    await client.close()


async def test_no_cooldown_configured_never_blocks(redis_client):
    manager = CooldownManager(redis_client)
    automation_id = uuid.uuid4()
    user_id = f"user-{uuid.uuid4().hex[:8]}"

    await manager.start_cooldown(automation_id=automation_id, instagram_user_id=user_id, cooldown_seconds=0)

    assert await manager.is_on_cooldown(automation_id=automation_id, instagram_user_id=user_id) is False


async def test_cooldown_blocks_until_started(redis_client):
    manager = CooldownManager(redis_client)
    automation_id = uuid.uuid4()
    user_id = f"user-{uuid.uuid4().hex[:8]}"

    assert await manager.is_on_cooldown(automation_id=automation_id, instagram_user_id=user_id) is False

    await manager.start_cooldown(automation_id=automation_id, instagram_user_id=user_id, cooldown_seconds=60)

    assert await manager.is_on_cooldown(automation_id=automation_id, instagram_user_id=user_id) is True


async def test_cooldown_is_scoped_per_user(redis_client):
    manager = CooldownManager(redis_client)
    automation_id = uuid.uuid4()
    user_a = f"user-{uuid.uuid4().hex[:8]}"
    user_b = f"user-{uuid.uuid4().hex[:8]}"

    await manager.start_cooldown(automation_id=automation_id, instagram_user_id=user_a, cooldown_seconds=60)

    assert await manager.is_on_cooldown(automation_id=automation_id, instagram_user_id=user_a) is True
    assert await manager.is_on_cooldown(automation_id=automation_id, instagram_user_id=user_b) is False


async def test_unlimited_triggers_never_exceeded(redis_client):
    counter = TriggerCounter(redis_client)
    automation_id = uuid.uuid4()
    user_id = f"user-{uuid.uuid4().hex[:8]}"

    for _ in range(5):
        await counter.increment(automation_id=automation_id, instagram_user_id=user_id)

    assert (
        await counter.is_exceeded(
            automation_id=automation_id, instagram_user_id=user_id, max_triggers_per_user=None
        )
        is False
    )


async def test_trigger_limit_is_enforced(redis_client):
    counter = TriggerCounter(redis_client)
    automation_id = uuid.uuid4()
    user_id = f"user-{uuid.uuid4().hex[:8]}"

    for _ in range(3):
        assert (
            await counter.is_exceeded(
                automation_id=automation_id, instagram_user_id=user_id, max_triggers_per_user=3
            )
            is False
        )
        await counter.increment(automation_id=automation_id, instagram_user_id=user_id)

    assert (
        await counter.is_exceeded(
            automation_id=automation_id, instagram_user_id=user_id, max_triggers_per_user=3
        )
        is True
    )
