"""Async Redis client wrapper providing caching, rate limiting and idempotency helpers.

A single `RedisClient` instance is created per service at startup and reused
for all three concerns so we only maintain one connection pool.
"""

import json
from typing import Any

from redis.asyncio import ConnectionPool, Redis

from sendlo_shared.logging import get_logger

logger = get_logger("sendlo.redis")

# One atomic step. INCR followed by a separate EXPIRE leaves a counter that
# never resets if the process dies (or the connection drops) in between,
# which would lock the identifier out permanently. The TTL check also
# repairs any such counter left behind by the old two-step version.
_COUNT_IN_WINDOW_LUA = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


class RedisClient:
    """Thin wrapper around `redis.asyncio.Redis` with app-level helpers."""

    def __init__(self, redis_url: str) -> None:
        self._pool = ConnectionPool.from_url(redis_url, decode_responses=True)
        self.client: Redis = Redis(connection_pool=self._pool)

    async def close(self) -> None:
        await self.client.aclose()
        await self._pool.disconnect()

    async def check_connection(self) -> bool:
        """Used by /health endpoints to verify Redis connectivity."""
        try:
            return bool(await self.client.ping())
        except Exception as exc:
            # error_type only — not str(exc)/the redis_url, to avoid ever
            # logging connection parameters.
            logger.warning("redis.check_connection_failed", extra={"error_type": type(exc).__name__})
            return False

    # ------------------------------------------------------------------
    # Caching
    # ------------------------------------------------------------------
    async def get_json(self, key: str) -> Any | None:
        raw = await self.client.get(key)
        return json.loads(raw) if raw is not None else None

    async def set_json(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> None:
        await self.client.set(key, json.dumps(value), ex=ttl_seconds)

    async def delete(self, key: str) -> None:
        await self.client.delete(key)

    # ------------------------------------------------------------------
    # Rate limiting (fixed window counter)
    # ------------------------------------------------------------------
    async def is_rate_limited(
        self, identifier: str, *, limit: int, window_seconds: int
    ) -> bool:
        """Return True if `identifier` has exceeded `limit` requests in the window."""
        key = f"ratelimit:{identifier}"
        count = await self.client.eval(_COUNT_IN_WINDOW_LUA, 1, key, window_seconds)
        return int(count) > limit

    # ------------------------------------------------------------------
    # Idempotency
    # ------------------------------------------------------------------
    async def acquire_idempotency_lock(self, idempotency_key: str, *, ttl_seconds: int = 86400) -> bool:
        """Atomically claim an idempotency key. Returns True if this is the first claim."""
        was_set = await self.client.set(
            f"idempotency:{idempotency_key}", "1", ex=ttl_seconds, nx=True
        )
        return bool(was_set)

    async def release_idempotency_lock(self, idempotency_key: str) -> None:
        """Undo `acquire_idempotency_lock` (e.g. the locked operation actually failed).

        Callers must use this rather than `delete(idempotency_key)` directly
        — the `idempotency:` prefix `acquire_idempotency_lock` adds is
        otherwise easy to forget to mirror, silently leaving the real lock
        key in place while deleting a key that was never set.
        """
        await self.client.delete(f"idempotency:{idempotency_key}")

    # ------------------------------------------------------------------
    # Temporary webhook payload storage
    # ------------------------------------------------------------------
    async def store_temp_payload(self, key: str, payload: dict, *, ttl_seconds: int = 3600) -> None:
        await self.set_json(f"webhook:temp:{key}", payload, ttl_seconds=ttl_seconds)

    async def get_temp_payload(self, key: str) -> dict | None:
        return await self.get_json(f"webhook:temp:{key}")


from sendlo_shared.redis.rate_limit import build_rate_limit_dependency, rate_limit_ip_key  # noqa: E402

__all__ = ["RedisClient", "build_rate_limit_dependency", "rate_limit_ip_key"]
