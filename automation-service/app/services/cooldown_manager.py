"""Per-automation, per-user cooldown enforcement in Redis.

Uses `redis_client.client` (the raw `redis.asyncio.Redis` instance already
exposed by `sendlo_shared.redis.RedisClient`) directly for a plain `SET NX EX`
— shared-lib's `acquire_idempotency_lock` does the same operation but under
an `idempotency:` key prefix that doesn't fit this concern, and adding a
second near-duplicate shared-lib method for one extra key prefix isn't
worth it for a single call site.
"""

import uuid

from sendlo_shared.redis import RedisClient


def _cooldown_key(automation_id: uuid.UUID, instagram_user_id: str) -> str:
    return f"automation:{automation_id}:user:{instagram_user_id}"


class CooldownManager:
    def __init__(self, redis_client: RedisClient) -> None:
        self._redis = redis_client

    async def is_on_cooldown(self, *, automation_id: uuid.UUID, instagram_user_id: str) -> bool:
        return bool(await self._redis.client.exists(_cooldown_key(automation_id, instagram_user_id)))

    async def start_cooldown(
        self, *, automation_id: uuid.UUID, instagram_user_id: str, cooldown_seconds: int
    ) -> None:
        """No-op if `cooldown_seconds` is 0 (automation has no cooldown configured)."""
        if cooldown_seconds <= 0:
            return
        await self._redis.client.set(
            _cooldown_key(automation_id, instagram_user_id), "1", ex=cooldown_seconds
        )
