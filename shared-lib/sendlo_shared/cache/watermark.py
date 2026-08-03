"""Cross-service cache contract for DM watermark behavior (Payment Service
2.0.2). `payment-service` owns `plans.features.branding.watermark` and
publishes it on `EntitlementChangedEvent` (fired on every subscription-
status-relevant transition); `instagram-service`'s `watermark_cache_consumer`
worker materializes those events into this Redis key, and `DeliveryManager`
reads it directly at send time — no HTTP call to payment-service on the
DM-send hot path, same contract-lives-in-shared-lib reasoning as
`sendlo_shared.cache.capability`.

Free-tier users never have a `Subscription` row, so they never fire
`EntitlementChangedEvent` and never populate this cache — deliberately
different from `capability`'s fail-closed default. See
`sendlo_shared.watermark.get_watermark_config`, the read-side helper.
"""

from pydantic import BaseModel


def watermark_cache_key(user_id: str) -> str:
    return f"watermark:{user_id}"


class WatermarkConfig(BaseModel):
    """Mirrors `Plan.features.branding.watermark`'s shape (Payment Service
    2.0.1). Typed rather than a loose dict specifically because this value
    crosses a serialization boundary (event -> Redis -> a different
    service) where a key typo would silently fail to watermark anything in
    production instead of erroring loudly."""

    enabled: bool = False
    type: str = "text"
    text: str | None = None
    image: str | None = None
    position: str = "footer"
    opacity: int = 100
    size: str = "small"


class WatermarkCacheEntry(BaseModel):
    """The value stored at `watermark_cache_key(user_id)`. `subscription_active`
    is carried through from `EntitlementChangedEvent` so the read side can
    distinguish "an active plan with watermarking explicitly off" from "no
    confirmed active entitlement at all" (the latter defaults to the
    free-tier watermark — see `get_watermark_config`)."""

    subscription_active: bool
    watermark: WatermarkConfig | None = None
