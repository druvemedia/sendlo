"""Read-side helper for effective plan usage limits (Usage & Limits
Tracking, Phase 2). See `sendlo_shared.cache.entitlement` for the cache
contract and the write side (each service's own `entitlement_cache_consumer`).

Same fail-open-to-free-tier reasoning as `sendlo_shared.watermark`: a
missing cache entry means "no confirmed active paid entitlement," which
*is* Free tier - Free users structurally never populate this cache (no
`Subscription` row is ever created for them), so the caller's own
already-established free-tier limits constant is the correct fallback, not
an error and not "unlimited."
"""

from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.redis import RedisClient


async def get_effective_limits(
    redis_client: RedisClient, user_id: str, *, free_tier_default: dict[str, int]
) -> dict[str, int]:
    """`free_tier_default` is the caller's own product decision (each
    consuming service already has one - e.g. payment-service's
    `DEFAULT_FREE_TIER_LIMITS`) for what an unconfirmed/Free user's limits
    are, mirroring `get_watermark_config`'s `free_tier_default` parameter.
    """
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is None:
        return free_tier_default

    entry = EntitlementCacheEntry.model_validate(cached)
    if not entry.subscription_active:
        return free_tier_default
    return entry.limits


async def get_effective_features(
    redis_client: RedisClient, user_id: str, *, free_tier_default: dict
) -> dict:
    """`features` counterpart to `get_effective_limits` - same fail-open-to-
    free-tier reasoning (a missing/inactive cache entry means Free tier, not
    an error), same shape of contract. `free_tier_default` is the caller's
    own product decision (e.g. `{}` - Free tier has no plan-gated features)
    for what an unconfirmed/Free user's features are.
    """
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is None:
        return free_tier_default

    entry = EntitlementCacheEntry.model_validate(cached)
    if not entry.subscription_active:
        return free_tier_default
    return entry.features


async def get_entitlement(redis_client: RedisClient, user_id: str) -> EntitlementCacheEntry | None:
    """The full cached entry (including billing period), for callers that
    need more than just the limits dict - e.g. the usage gate, which also
    needs `period_start`/`period_end` to compute the counter key and TTL.
    Returns `None` for a Free user (never populated) exactly like a missing
    key - callers needing period info for Free users must supply their own
    synthesized period, same as `get_effective_limits`'s `free_tier_default`.
    """
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is None:
        return None
    return EntitlementCacheEntry.model_validate(cached)
