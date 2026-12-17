"""Rate-limiter behaviour against a real Redis (DB 15, same isolation as the
other Redis-backed suites)."""

import asyncio
import os
import uuid

import pytest

from sendlo_shared.redis import RedisClient, rate_limit_ip_key

REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.mark.asyncio
async def test_parallel_requests_cannot_exceed_the_limit():
    client = RedisClient(REDIS_URL)
    identifier = f"rl-{uuid.uuid4().hex}"
    try:
        results = await asyncio.gather(
            *(client.is_rate_limited(identifier, limit=5, window_seconds=60) for _ in range(30))
        )
        assert results.count(False) == 5
        assert 0 < await client.client.ttl(f"ratelimit:{identifier}") <= 60
    finally:
        await client.client.delete(f"ratelimit:{identifier}")
        await client.close()


@pytest.mark.asyncio
async def test_counter_left_without_expiry_is_repaired():
    """A counter stranded without a TTL (process died between the old INCR
    and EXPIRE) must not lock the identifier out forever."""
    client = RedisClient(REDIS_URL)
    identifier = f"rl-{uuid.uuid4().hex}"
    key = f"ratelimit:{identifier}"
    try:
        await client.client.set(key, 99)
        assert await client.is_rate_limited(identifier, limit=5, window_seconds=60) is True
        assert 0 < await client.client.ttl(key) <= 60
    finally:
        await client.client.delete(key)
        await client.close()


def test_ipv6_clients_are_limited_per_64():
    assert rate_limit_ip_key("2001:db8:1:2::1") == rate_limit_ip_key("2001:db8:1:2:ffff::9")
    assert rate_limit_ip_key("2001:db8:1:2::1") != rate_limit_ip_key("2001:db8:1:3::1")
    assert rate_limit_ip_key("::ffff:203.0.113.7") == "203.0.113.7"
    assert rate_limit_ip_key("203.0.113.7") == "203.0.113.7"
    assert rate_limit_ip_key("testclient") == "testclient"
