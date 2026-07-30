"""Tests for `MetaRateLimiter` against a real Redis instance — the fixed-window
counter behavior (and the app -> page -> creator short-circuit) is exactly
what production relies on, not worth mocking out.
"""

import uuid

import pytest
import pytest_asyncio

from app.core.config import Settings
from app.services.rate_limiter import MetaRateLimiter
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

REDIS_URL = isolated_redis_url()


def _make_settings(**overrides) -> Settings:
    defaults = dict(
        META_RATE_LIMIT_PER_APP_PER_HOUR=1000,
        META_RATE_LIMIT_PER_PAGE_PER_HOUR=200,
        META_RATE_LIMIT_PER_CREATOR_PER_HOUR=200,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    # The app-level tier is a single global key (not scoped to test data like
    # the page/creator tiers) — flush so repeated test runs don't accumulate
    # into it and eventually make the "under limit" tests flaky.
    await client.client.flushdb()
    yield client
    await client.close()


@pytest.mark.asyncio
async def test_under_limit_is_not_rate_limited(redis_client):
    limiter = MetaRateLimiter(redis_client, settings=_make_settings())
    account_id, user_id = uuid.uuid4(), uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, user_id=user_id) is False


@pytest.mark.asyncio
async def test_exceeding_per_page_limit_blocks_further_sends(redis_client):
    limiter = MetaRateLimiter(redis_client, settings=_make_settings(META_RATE_LIMIT_PER_PAGE_PER_HOUR=2))
    account_id, user_id = uuid.uuid4(), uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_id, user_id=user_id) is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, user_id=user_id) is False
    assert await limiter.is_rate_limited(instagram_account_id=account_id, user_id=user_id) is True


@pytest.mark.asyncio
async def test_per_page_limit_does_not_affect_a_different_page(redis_client):
    limiter = MetaRateLimiter(redis_client, settings=_make_settings(META_RATE_LIMIT_PER_PAGE_PER_HOUR=1))
    account_a, account_b, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_a, user_id=user_id) is False
    assert await limiter.is_rate_limited(instagram_account_id=account_b, user_id=user_id) is False


@pytest.mark.asyncio
async def test_exceeding_per_creator_limit_blocks_even_a_different_page(redis_client):
    """The per-creator tier is keyed on `user_id`, not `instagram_account_id` —
    a creator managing two connected accounts still shares one creator-level quota.
    """
    limiter = MetaRateLimiter(
        redis_client,
        settings=_make_settings(META_RATE_LIMIT_PER_PAGE_PER_HOUR=1000, META_RATE_LIMIT_PER_CREATOR_PER_HOUR=1),
    )
    account_a, account_b, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    assert await limiter.is_rate_limited(instagram_account_id=account_a, user_id=user_id) is False
    assert await limiter.is_rate_limited(instagram_account_id=account_b, user_id=user_id) is True
