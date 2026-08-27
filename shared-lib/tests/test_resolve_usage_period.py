"""Usage & Limits Tracking, Phase 6/8: `resolve_usage_period` is what
`SendDMExecutor`/`PublicReplyExecutor`/`AutomationService` actually call to
get the `(limits, period_id, period_end)` a `check_and_consume`/`release`
pair needs — tested against real Redis, same reasoning as `test_usage_gate.py`.

The period itself is always `current_usage_period()` (a UTC calendar
month) — deliberately independent of any cached billing-cycle dates, even
for an active paid subscription. See `current_usage_period`'s docstring for
the full reasoning (yearly-plan monthly resets, upgrade/downgrade usage
carry-over, downgrade-below-usage blocking - Phase 8's requirements).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.config import get_base_settings
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import current_usage_period, resolve_usage_period
from sendlo_shared.usage.gate import usage_period_id

REDIS_URL = get_base_settings().redis_url


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    yield client
    await client.close()


@pytest.fixture
def user_id():
    return f"period-test-{uuid.uuid4().hex[:8]}"


def _expected_period_id() -> str:
    period_start, _ = current_usage_period()
    return usage_period_id(period_start)


@pytest.mark.asyncio
async def test_no_cache_entry_falls_back_to_free_tier_limits_and_the_current_calendar_month(redis_client, user_id):
    free_tier_default = {"monthly_dm": 1000}

    limits, period_id, period_end = await resolve_usage_period(
        redis_client, user_id, free_tier_default_limits=free_tier_default
    )

    assert limits == free_tier_default
    assert period_id == _expected_period_id()
    assert period_end > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_inactive_subscription_still_uses_whatever_limits_are_cached(redis_client, user_id):
    """`get_effective_limits` deliberately never branches on
    `subscription_active` — it trusts whatever `.limits` a cache entry
    carries, full stop. The "inactive subscription gets free-tier limits"
    guarantee is enforced entirely on the *publisher* side: payment-service's
    `republish_entitlement_for_user` always computes `limits` from the free
    Plan (merged with any override) before publishing `subscription_active=False`
    (see its docstring: "Consumers need no changes: they already treat
    subscription_active=False as their free-tier signal" — meaning the
    publisher guarantees `.limits` is already correct, not that the reader
    special-cases the flag). So a cache entry with `subscription_active=False`
    and non-free-tier limits is not a state real code ever produces — this
    test proves the cache is honored verbatim either way, using a
    deliberately-different value from `free_tier_default` so the assertion
    can't pass by coincidence.
    """
    cached_limits = {"monthly_dm": 5}
    await redis_client.set_json(
        entitlement_cache_key(user_id),
        EntitlementCacheEntry(subscription_active=False, limits=cached_limits).model_dump(mode="json"),
    )
    free_tier_default = {"monthly_dm": 1000}

    limits, period_id, _period_end = await resolve_usage_period(
        redis_client, user_id, free_tier_default_limits=free_tier_default
    )

    assert limits == cached_limits
    assert period_id == _expected_period_id()


@pytest.mark.asyncio
async def test_active_subscription_uses_its_own_limits_but_still_the_calendar_month_period(redis_client, user_id):
    """Limits come from the cache immediately (an upgrade/downgrade takes
    effect on the very next check) - but the period is ALWAYS the current
    calendar month, never the subscription's own (possibly yearly, possibly
    just-reset-by-an-immediate-upgrade) billing cycle dates."""
    billing_period_start = datetime(2020, 1, 1, tzinfo=timezone.utc)  # deliberately not the current month
    await redis_client.set_json(
        entitlement_cache_key(user_id),
        EntitlementCacheEntry(
            subscription_active=True,
            limits={"monthly_dm": 500},
            period_start=billing_period_start,
            period_end=billing_period_start + timedelta(days=365),
        ).model_dump(mode="json"),
    )

    limits, period_id, period_end = await resolve_usage_period(
        redis_client, user_id, free_tier_default_limits={"monthly_dm": 1000}
    )

    assert limits == {"monthly_dm": 500}
    assert period_id == _expected_period_id()  # NOT usage_period_id(billing_period_start)
    _, expected_period_end = current_usage_period()
    assert period_end == expected_period_end


@pytest.mark.asyncio
async def test_current_usage_period_is_a_utc_calendar_month():
    now = datetime(2026, 3, 14, 8, 30, tzinfo=timezone.utc)

    period_start, period_end = current_usage_period(now)

    assert period_start == datetime(2026, 3, 1, tzinfo=timezone.utc)
    assert period_end == datetime(2026, 4, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_current_usage_period_defaults_to_now():
    period_start, period_end = current_usage_period()

    now = datetime.now(timezone.utc)
    assert period_start <= now < period_end
    assert period_start.day == 1
