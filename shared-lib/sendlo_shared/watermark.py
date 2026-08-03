"""Read-side helper for DM watermark behavior (Payment Service 2.0.2). See
`sendlo_shared.cache.watermark` for the cache contract and the write side
(`instagram-service`'s `watermark_cache_consumer`).

Unlike `sendlo_shared.capabilities`'s fail-closed default (a missing cache
entry denies access), a missing entry here means "no confirmed active paid
entitlement" — which *is* Free tier, and Free tier's product intent is
watermark-on. Defaulting the other way would mean every Free user, who
structurally can never populate this cache (no `Subscription` row is ever
created for them), sends unwatermarked messages permanently.
"""

from sendlo_shared.cache import WatermarkCacheEntry, WatermarkConfig, watermark_cache_key
from sendlo_shared.redis import RedisClient


async def get_watermark_config(redis_client: RedisClient, user_id: str, *, free_tier_default: WatermarkConfig) -> WatermarkConfig:
    """`free_tier_default` is the caller's own product decision (in
    `instagram-service`, not shared-lib) for what an unconfirmed/Free
    sender's watermark looks like — see the caller for why it's a small
    hardcoded constant rather than fetched from `payment-service`."""
    cached = await redis_client.get_json(watermark_cache_key(user_id))
    if cached is None:
        return free_tier_default

    entry = WatermarkCacheEntry.model_validate(cached)
    if not entry.subscription_active:
        return free_tier_default
    return entry.watermark or WatermarkConfig(enabled=False)
