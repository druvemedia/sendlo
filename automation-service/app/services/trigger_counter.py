"""Per-automation, per-user lifetime trigger counting in Redis.

Unlike cooldown (a rolling time window), `max_triggers_per_user` is a
lifetime cap with no natural expiry, so this is a plain `INCR` with no TTL —
see `CooldownManager`'s docstring for why this talks to
`redis_client.client` directly rather than going through a shared-lib helper.
"""

import uuid

from sendlo_shared.redis import RedisClient


def _count_key(automation_id: uuid.UUID, instagram_user_id: str) -> str:
    return f"automation:{automation_id}:count:{instagram_user_id}"


class TriggerCounter:
    def __init__(self, redis_client: RedisClient) -> None:
        self._redis = redis_client

    async def get_count(self, *, automation_id: uuid.UUID, instagram_user_id: str) -> int:
        raw = await self._redis.client.get(_count_key(automation_id, instagram_user_id))
        return int(raw) if raw is not None else 0

    async def is_exceeded(
        self, *, automation_id: uuid.UUID, instagram_user_id: str, max_triggers_per_user: int | None
    ) -> bool:
        """`max_triggers_per_user=None` means unlimited — never exceeded."""
        if max_triggers_per_user is None:
            return False
        count = await self.get_count(automation_id=automation_id, instagram_user_id=instagram_user_id)
        return count >= max_triggers_per_user

    async def increment(self, *, automation_id: uuid.UUID, instagram_user_id: str) -> int:
        return await self._redis.client.incr(_count_key(automation_id, instagram_user_id))
