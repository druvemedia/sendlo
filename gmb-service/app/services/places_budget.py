"""GMB-AUDIT-6.1: the service-wide daily Google Places request budget.

Every Places request is billed to Sendlo's Cloud project, so each one must first RESERVE one unit of a daily
budget (`GMB_PLACES_DAILY_REQUEST_BUDGET`, per UTC day). The check-and-increment is one Redis Lua script, so it
is atomic across every process and coroutine: concurrent requests can never push the count past the budget.

  * a reservation is taken BEFORE the network call and is not refunded (a request that reached Google may be
    billed whatever its outcome) — the budget counts attempts, conservatively;
  * exhausted -> refused (`PlacesErrorCode.BUDGET_EXHAUSTED`); nothing is queued for later;
  * Redis unreachable -> refused (`BUDGET_UNAVAILABLE`): unmetered spend is never allowed (fail closed).

Only the date and a count are stored — no query, place, user or location data.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.places_budget")

KEY_PREFIX = "gmb:places:budget:"
_TTL_SECONDS = 2 * 24 * 3600  # the day's counter outlives its own day, then disappears

# KEYS[1] = today's counter; ARGV[1] = budget; ARGV[2] = ttl. Returns the new count, or -1 when exhausted.
_RESERVE_LUA = """
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
if used >= tonumber(ARGV[1]) then
  return -1
end
used = redis.call('INCR', KEYS[1])
if used == 1 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return used
"""


class BudgetExhausted(Exception):
    pass


class BudgetUnavailable(Exception):
    pass


class PlacesRequestBudget:
    def __init__(self, redis, *, daily_budget: int, key_prefix: str = KEY_PREFIX) -> None:
        """`redis` is a `redis.asyncio.Redis` (e.g. `app.core.redis.redis_client.client`)."""
        self._redis = redis
        self._daily_budget = daily_budget
        self._prefix = key_prefix
        self._script = redis.register_script(_RESERVE_LUA)

    def key_for(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        return f"{self._prefix}{now.astimezone(timezone.utc):%Y-%m-%d}"

    async def reserve(self, *, now: datetime | None = None) -> int:
        """Reserve one request for today. Returns the count used so far today (including this one)."""
        if self._daily_budget <= 0:
            raise BudgetExhausted
        try:
            used = int(await self._script(keys=[self.key_for(now)], args=[self._daily_budget, _TTL_SECONDS]))
        except Exception as exc:  # noqa: BLE001 - any Redis failure fails closed
            logger.warning("gmb_places.budget_unavailable", extra={"error_type": type(exc).__name__})
            raise BudgetUnavailable from None
        if used < 0:
            logger.warning("gmb_places.budget_exhausted", extra={"daily_budget": self._daily_budget})
            raise BudgetExhausted
        return used

    async def used_today(self, *, now: datetime | None = None) -> int:
        try:
            value = await self._redis.get(self.key_for(now))
        except Exception:  # noqa: BLE001 - informational only
            return -1
        return int(value or 0)
