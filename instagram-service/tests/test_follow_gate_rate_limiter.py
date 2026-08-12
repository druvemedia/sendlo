"""Tests for `FollowGateRateLimiter` against a real Redis instance — same
reasoning as `test_rate_limiter.py`: the fixed-window counter behavior and
the recipient -> account short-circuit are exactly what production relies on.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.services.follow_gate_rate_limiter import FollowGateRateLimiter
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


def _make_settings(**overrides) -> Settings:
    defaults = dict(
        FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR=10,
        FOLLOW_GATE_RATE_LIMIT_PER_ACCOUNT_PER_HOUR=500,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    yield client
    await client.close()


@pytest.mark.asyncio
async def test_under_limit_is_not_rate_limited(redis_client):
    limiter = FollowGateRateLimiter(redis_client, settings=_make_settings())
    account_id = uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is False


@pytest.mark.asyncio
async def test_exceeding_per_recipient_limit_blocks_further_checks(redis_client):
    limiter = FollowGateRateLimiter(
        redis_client, settings=_make_settings(FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR=2)
    )
    account_id = uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is True


@pytest.mark.asyncio
async def test_per_recipient_limit_does_not_affect_a_different_recipient(redis_client):
    limiter = FollowGateRateLimiter(
        redis_client, settings=_make_settings(FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR=1)
    )
    account_id = uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-2") is False


@pytest.mark.asyncio
async def test_exceeding_per_account_limit_blocks_even_a_different_recipient(redis_client):
    limiter = FollowGateRateLimiter(
        redis_client,
        settings=_make_settings(
            FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR=1000, FOLLOW_GATE_RATE_LIMIT_PER_ACCOUNT_PER_HOUR=1
        ),
    )
    account_id = uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-1") is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, recipient_id="fan-2") is True
