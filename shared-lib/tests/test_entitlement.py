"""Unit tests for `get_effective_limits`/`get_effective_features` — the
read-side helper every entitlement-consuming service (automation-service,
instagram-service, usage-service) calls. Admin Control Plane project: pins
the fix for a real defect found during the final cross-service regression
gate — these functions used to discard a cached entry entirely whenever
`subscription_active=False`, which silently broke every free-tier/
cancelled-subscriber entitlement override (the override persisted and
cached correctly; no consumer ever actually saw it, since the read helper
threw the cache away and returned the hardcoded default instead). The fix:
trust a cached entry whenever one exists; `free_tier_default` is used only
when there is no cache entry at all.
"""

import uuid

import pytest
import pytest_asyncio

from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.entitlement import get_effective_features, get_effective_limits
from sendlo_shared.redis import RedisClient

from redis_test_utils import isolated_redis_url

# `isolated_redis_url()` reads the same `REDIS_URL` env var every other
# shared-lib Redis test uses (host-side via Docker port-forwarding, or the
# Docker network hostname `redis://redis:6379/0` when run inside a service
# container) and rewrites only the DB index to 15, so `flushdb()` below can
# never touch whatever a live/dev Redis on that same host is using.
REDIS_URL = isolated_redis_url()


@pytest_asyncio.fixture
async def redis_client():
    client = RedisClient(REDIS_URL)
    await client.client.flushdb()
    yield client
    await client.close()


def _unique_user_id() -> str:
    return str(uuid.uuid4())


async def _seed_entitlement(redis_client, user_id, **overrides) -> None:
    defaults = dict(subscription_active=True, plan_id=str(uuid.uuid4()), limits={}, features={})
    defaults.update(overrides)
    await redis_client.set_json(entitlement_cache_key(user_id), EntitlementCacheEntry(**defaults).model_dump(mode="json"))


@pytest.mark.asyncio
async def test_no_cache_entry_returns_the_free_tier_default(redis_client):
    """A user who has never been subscribed AND never received an override
    never populates this cache at all — the only case `free_tier_default`
    should still apply."""
    user_id = _unique_user_id()

    limits = await get_effective_limits(redis_client, user_id, free_tier_default={"accounts": 1})
    features = await get_effective_features(redis_client, user_id, free_tier_default={"workflow": {}})

    assert limits == {"accounts": 1}
    assert features == {"workflow": {}}


@pytest.mark.asyncio
async def test_active_subscription_returns_cached_limits_and_features(redis_client):
    user_id = _unique_user_id()
    await _seed_entitlement(
        redis_client, user_id, subscription_active=True,
        limits={"accounts": 50}, features={"workflow": {"follow_gate": True}},
    )

    limits = await get_effective_limits(redis_client, user_id, free_tier_default={"accounts": 1})
    features = await get_effective_features(redis_client, user_id, free_tier_default={})

    assert limits == {"accounts": 50}
    assert features == {"workflow": {"follow_gate": True}}


@pytest.mark.asyncio
async def test_free_tier_override_with_no_subscription_is_trusted_not_discarded(redis_client):
    """The exact defect this test locks in: `subscription_active=False`
    with a real, override-merged cache entry (the shape
    `SubscriptionService.republish_entitlement_for_user`'s free-tier branch
    publishes) must return the CACHED values, not silently fall back to
    `free_tier_default` and discard the admin's override."""
    user_id = _unique_user_id()
    await _seed_entitlement(
        redis_client, user_id, subscription_active=False, plan_id=None,
        limits={"accounts": 9, "monthly_dm": 50000},
        features={"workflow": {"follow_gate": True}, "support": {"priority": True}},
    )

    limits = await get_effective_limits(redis_client, user_id, free_tier_default={"accounts": 1, "monthly_dm": 1000})
    features = await get_effective_features(redis_client, user_id, free_tier_default={})

    assert limits == {"accounts": 9, "monthly_dm": 50000}
    assert features == {"workflow": {"follow_gate": True}, "support": {"priority": True}}


@pytest.mark.asyncio
async def test_cancelled_subscriber_with_an_override_is_also_trusted(redis_client):
    """Same defect, the other scenario it covers (§8a scenario #2): a
    formerly-subscribed, now-cancelled user with a still-active override —
    `subscription_active=False`, but the cache holds free-tier defaults
    merged with the override, not a bare default."""
    user_id = _unique_user_id()
    await _seed_entitlement(
        redis_client, user_id, subscription_active=False, plan_id=None,
        limits={"accounts": 3}, features={"workflow": {"follow_gate": True}},
    )

    limits = await get_effective_limits(redis_client, user_id, free_tier_default={"accounts": 1})
    features = await get_effective_features(redis_client, user_id, free_tier_default={})

    assert limits == {"accounts": 3}
    assert features == {"workflow": {"follow_gate": True}}


@pytest.mark.asyncio
async def test_removing_the_override_reverts_to_free_tier_default(redis_client):
    """Deleting an override (payment-service's `delete_override_for_user`)
    deletes the cache-backing row too — the next read then has no cache
    entry at all and correctly falls back to `free_tier_default`."""
    user_id = _unique_user_id()
    await _seed_entitlement(redis_client, user_id, subscription_active=False, limits={"accounts": 9})
    await redis_client.delete(entitlement_cache_key(user_id))

    limits = await get_effective_limits(redis_client, user_id, free_tier_default={"accounts": 1})

    assert limits == {"accounts": 1}
