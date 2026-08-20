"""Read-side helper for DM watermark behavior (Payment Service 2.0.2).

Free Plan Watermark Propagation fix (see
docs/FREE_PLAN_WATERMARK_PROPAGATION_AUDIT.md): this used to read its own
parallel per-user cache (`watermark_cache_key` / `WatermarkCacheEntry`,
`sendlo_shared.cache.watermark`) with a two-tier fallback that never
consulted the canonical Free Plan cache (`entitlement:free_plan`) at all,
and separately discarded a perfectly valid cached watermark whenever
`subscription_active` was `False` — silently throwing away, among other
things, every free-tier user's entitlement-override-merged watermark, the
exact bug `sendlo_shared.entitlement`'s `EntitlementCacheEntry` handling
already fixed for limits/features (see that module's docstring). Rather
than re-fixing a second, separate copy of the same precedence logic, this
now derives the watermark from the *same* effective-entitlement cache
tiers `get_effective_features`/`get_effective_limits` already use
(`entitlement_cache_key`/`free_plan_cache_key`, `EntitlementCacheEntry`) —
one entitlement system, one precedence model, not two. `branding.watermark`
was already present in `EntitlementCacheEntry.features` for every existing
writer of that cache (both `handle_entitlement_changed` and
`handle_free_plan_changed` in every service's cache consumer worker) —
nothing new to plumb through.

A cache tier that answers but has no `branding.watermark` key at all (e.g.
Enterprise, which is never configured with one) means "this plan doesn't
watermark" — `WatermarkConfig(enabled=False)`, not the hardcoded default.
`free_tier_default` now applies only when *no* tier answers at all (no
per-user entry, no `entitlement:free_plan` key either) — the same narrow
disaster-recovery/cold-boot case `get_effective_limits`/`get_effective_features`
already reserve their own hardcoded defaults for. Product intent for that
case is unchanged: fail open to Free tier's watermark-on default, never
unwatermarked (see the reasoning below).

Unlike `sendlo_shared.capabilities`'s fail-closed default (a missing cache
entry denies access), no effective entitlement configuration at all means
"no confirmed active paid entitlement" — which *is* Free tier, and Free
tier's product intent is watermark-on. Defaulting the other way would mean
every Free user sends unwatermarked messages whenever the cache is cold.
"""

from sendlo_shared.cache import EntitlementCacheEntry, WatermarkConfig, entitlement_cache_key, free_plan_cache_key
from sendlo_shared.redis import RedisClient


def _watermark_from_features(features: dict) -> WatermarkConfig:
    watermark_data = features.get("branding", {}).get("watermark")
    return WatermarkConfig.model_validate(watermark_data) if watermark_data else WatermarkConfig(enabled=False)


async def get_watermark_config(redis_client: RedisClient, user_id: str, *, free_tier_default: WatermarkConfig) -> WatermarkConfig:
    """`free_tier_default` is the caller's own product decision (in
    `instagram-service`, not shared-lib) for what an unconfirmed/Free
    sender's watermark looks like when no effective entitlement
    configuration exists at all — see the caller for why it's a small
    hardcoded constant rather than fetched from `payment-service`."""
    cached = await redis_client.get_json(entitlement_cache_key(user_id))
    if cached is not None:
        return _watermark_from_features(EntitlementCacheEntry.model_validate(cached).features)

    free_plan_cached = await redis_client.get_json(free_plan_cache_key())
    if free_plan_cached is not None:
        return _watermark_from_features(EntitlementCacheEntry.model_validate(free_plan_cached).features)

    return free_tier_default
