"""Rate limiting for follow-gate verification *attempts* (Follow to Get
Link) — distinct from, and in addition to, `MetaRateLimiter`'s Meta-send
rate limiting (`DeliveryManager`/`MetaCallGuard` already apply that
automatically to every message this feature sends). This one protects
against a single recipient or account hammering the "I'm Following" button
against a real Meta API call, independent of whether each resulting
attempt would also trigger a message send — same fixed-window-counter
shape as `MetaRateLimiter`, built on the same `RedisClient.is_rate_limited`
primitive, checked recipient -> account, short-circuiting on the first
exceeded tier for the same "don't burn the shared tier's quota on a
request the more-specific tier was already going to reject" reasoning.
"""

import uuid

from app.core.config import Settings
from sendlo_shared.redis import RedisClient

_WINDOW_SECONDS = 60 * 60


class FollowGateRateLimiter:
    def __init__(self, redis_client: RedisClient, *, settings: Settings) -> None:
        self._redis = redis_client
        self._settings = settings

    async def is_rate_limited(self, *, instagram_account_id: uuid.UUID, recipient_id: str) -> bool:
        # Scoped to (account, recipient), not recipient alone — recipient_id
        # is the fan's own Instagram-scoped id, globally unique across every
        # creator on the platform, not account-scoped. The same fan could
        # plausibly interact with two different creators' automations; a
        # recipient-only key would incorrectly share one counter between
        # them (same reasoning `get_waiting_execution` already scopes on
        # `(instagram_account_id, recipient_id)` together, not recipient_id
        # alone).
        if await self._redis.is_rate_limited(
            f"follow_gate:recipient:{instagram_account_id}:{recipient_id}",
            limit=self._settings.follow_gate_rate_limit_per_recipient_per_hour,
            window_seconds=_WINDOW_SECONDS,
        ):
            return True
        return await self._redis.is_rate_limited(
            f"follow_gate:account:{instagram_account_id}",
            limit=self._settings.follow_gate_rate_limit_per_account_per_hour,
            window_seconds=_WINDOW_SECONDS,
        )
