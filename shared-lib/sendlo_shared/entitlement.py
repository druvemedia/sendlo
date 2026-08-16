"""Read-side helper for effective plan usage limits (Usage & Limits
Tracking, Phase 2). See `sendlo_shared.cache.entitlement` for the cache
contract and the write side (each service's own `entitlement_cache_consumer`).

Same fail-open-to-free-tier reasoning as `sendlo_shared.watermark`: a
missing cache entry means "no confirmed active paid entitlement," which
*is* Free tier - Free users structurally never populate this cache (no
`Subscription` row is ever created for them), so the caller's own
already-established free-tier limits constant is the correct fallback, not
an error and not "unlimited."

Admin Control Plane project: a cached entry with `subscription_active=False`
is no longer necessarily a plain, un-customized Free-tier snapshot -
`SubscriptionService.republish_entitlement_for_user`'s free-tier branch
populates this same cache (with `subscription_active=False`) for a user who
has a user-keyed entitlement override but no subscription at all, and the
cached `limits`/`features` there are ALREADY the free-tier defaults merged
with that override - not a raw copy of the constant. Previously this module
special-cased `subscription_active=False` to discard the cached entry
entirely and return the caller's own `free_tier_default` instead, which
silently threw away every free-tier override on the read side (the override
persisted and cached correctly; no consumer ever actually saw it). A cached
entry, whenever one exists, is now always trusted as-is; `free_tier_default`
is used only when there is no cache entry at all - which, now, is exactly
"this user has neither a subscription nor an override" (a real Free-tier
user was never populated to begin with; a subscribed-and-then-cancelled or
overridden-and-never-subscribed user always has an entry, populated
correctly for either case by `republish_entitlement_for_user`).
"""

from sendlo_shared.cache import EntitlementCacheEntry, entitlement_cache_key
from sendlo_shared.redis import RedisClient


async def get_effective_limits(
    redis_client: RedisClient, user_id: str, *, free_tier_default: dict[str, int]
) -> dict[str, int]:
    """`free_tier_default` is the caller's own product decision (each
    consuming service already has one - e.g. payment-service's
    `DEFAULT_FREE_TIER_LIMITS`) for what a user with no cache entry at all
    (never subscribed, never overridden) is entitled to, mirroring
    `get_watermark_config`'s `free_tier_default` parameter.
    """
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is None:
        return free_tier_default

    entry = EntitlementCacheEntry.model_validate(cached)
    return entry.limits


async def get_effective_features(
    redis_client: RedisClient, user_id: str, *, free_tier_default: dict
) -> dict:
    """`features` counterpart to `get_effective_limits` - same fail-open-to-
    free-tier reasoning (no cache entry at all means Free tier, not an
    error), same shape of contract. `free_tier_default` is the caller's own
    product decision (e.g. `{}` - Free tier has no plan-gated features) for
    a user with no cache entry at all.
    """
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is None:
        return free_tier_default

    entry = EntitlementCacheEntry.model_validate(cached)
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
