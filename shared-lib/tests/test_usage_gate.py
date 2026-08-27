"""Usage & Limits Tracking, Phase 1: the atomic Redis gate is the
enforcement boundary the whole feature depends on for correctness under
concurrency (see the audit's 99->100/99->100 race example) — tested against
real Redis (docker-compose), not mocked, same reasoning as
`test_event_bus_idempotency.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from sendlo_shared.config import get_base_settings
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import check_and_consume, release, usage_counter_key

REDIS_URL = get_base_settings().redis_url


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    yield client
    await client.close()


@pytest.fixture
def user_id():
    return f"gate-test-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def period():
    period_id = f"period-{uuid.uuid4().hex[:8]}"
    period_end = datetime.now(timezone.utc) + timedelta(days=1)
    return period_id, period_end


@pytest.mark.asyncio
async def test_single_consumption_under_limit_is_allowed(redis_client, user_id, period):
    period_id, period_end = period

    result = await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits={"monthly_dm": 5, "monthly_messages": 5},
        period_id=period_id, period_end=period_end,
    )

    assert result.allowed is True
    assert result.metric_keys == ["monthly_dm", "monthly_messages"]
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id))) == 1
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_messages", period_id))) == 1


@pytest.mark.asyncio
async def test_consumption_at_exact_boundary_then_one_more_is_rejected(redis_client, user_id, period):
    period_id, period_end = period
    limits = {"monthly_dm": 3, "monthly_messages": 3}

    for _ in range(3):
        result = await check_and_consume(
            redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
        )
        assert result.allowed is True

    over_limit = await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
    )
    assert over_limit.allowed is False
    # rejection must not have incremented anything
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id))) == 3


@pytest.mark.asyncio
async def test_twenty_concurrent_callers_at_limit_ten_allows_exactly_ten(redis_client, user_id, period):
    """The audit's own boundary example: two (here, twenty) concurrent
    requests racing a limit must never let the counter exceed the limit."""
    period_id, period_end = period
    limits = {"monthly_dm": 10, "monthly_messages": 10}

    async def attempt():
        return await check_and_consume(
            redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
        )

    results = await asyncio.gather(*[attempt() for _ in range(20)])

    allowed_count = sum(1 for r in results if r.allowed)
    assert allowed_count == 10
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id))) == 10
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_messages", period_id))) == 10


@pytest.mark.asyncio
async def test_rejecting_one_paired_metric_consumes_neither(redis_client, user_id, period):
    """monthly_dm has room but monthly_messages (the shared pool) doesn't -
    the whole reservation must fail, not partially apply."""
    period_id, period_end = period
    limits = {"monthly_dm": 100, "monthly_messages": 0}

    result = await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
    )

    assert result.allowed is False
    assert await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id)) is None
    assert await redis_client.client.get(usage_counter_key(user_id, "monthly_messages", period_id)) is None


@pytest.mark.asyncio
async def test_unlimited_sentinel_always_allows(redis_client, user_id, period):
    period_id, period_end = period

    result = await check_and_consume(
        redis_client, user_id=user_id, metric_key="automation_runs", limits={"automation_runs": -1},
        period_id=period_id, period_end=period_end, quantity=1_000_000,
    )

    assert result.allowed is True


@pytest.mark.asyncio
async def test_metric_missing_from_effective_limits_is_denied_not_unlimited(redis_client, user_id, period):
    """A metric absent from the caller's resolved effective limits is a
    configuration gap, not a grant - must fail closed."""
    period_id, period_end = period

    result = await check_and_consume(
        redis_client, user_id=user_id, metric_key="automation_runs", limits={}, period_id=period_id, period_end=period_end
    )

    assert result.allowed is False


@pytest.mark.asyncio
async def test_release_undoes_a_reservation(redis_client, user_id, period):
    period_id, period_end = period
    limits = {"monthly_dm": 5, "monthly_messages": 5}

    await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
    )
    await release(redis_client, user_id=user_id, metric_key="monthly_dm", period_id=period_id)

    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id))) == 0
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_messages", period_id))) == 0

    # released capacity is usable again
    result = await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits=limits, period_id=period_id, period_end=period_end
    )
    assert result.allowed is True


@pytest.mark.asyncio
async def test_release_floors_at_zero_rather_than_going_negative(redis_client, user_id, period):
    """A release racing an unrelated period rollover (key already reset)
    must never leave a negative counter behind."""
    period_id, period_end = period

    await release(redis_client, user_id=user_id, metric_key="monthly_dm", period_id=period_id, quantity=5)

    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_dm", period_id))) == 0
    assert int(await redis_client.client.get(usage_counter_key(user_id, "monthly_messages", period_id))) == 0


@pytest.mark.asyncio
async def test_counter_key_gets_a_ttl_covering_the_period(redis_client, user_id, period):
    period_id, period_end = period

    await check_and_consume(
        redis_client, user_id=user_id, metric_key="monthly_dm", limits={"monthly_dm": 5, "monthly_messages": 5},
        period_id=period_id, period_end=period_end,
    )

    ttl = await redis_client.client.ttl(usage_counter_key(user_id, "monthly_dm", period_id))
    assert ttl > 0
