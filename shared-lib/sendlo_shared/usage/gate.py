"""Atomic, concurrency-safe plan-usage enforcement (Usage & Limits Tracking,
Phase 1). This is the hot-path primitive: `SendDMExecutor`/`PublicReplyExecutor`
(instagram-service) call `check_and_consume` directly against the shared
Redis instance, synchronously, before the Meta API call — no HTTP hop to
another service, same "contract lives in shared-lib, hot path only talks to
Redis" reasoning as `sendlo_shared.cache.watermark`.

A single call can gate multiple metric keys at once (e.g. a DM consumes
both `monthly_dm` and `monthly_messages` — see `resolve_consumption_keys`)
and the whole set succeeds or fails together: if any one key's limit would
be exceeded, none of them are incremented. This is what makes the
100-messages/month race in the audit ("two concurrent requests at 99 -> both
succeed -> 101") impossible — Redis executes the Lua script single-threaded,
so the second caller's script invocation always observes the first's
already-applied increment.

`release` is the compensating action for a reservation whose corresponding
send then failed at Meta (a rejected/timed-out Graph API call must not cost
quota — see the audit's "don't double-charge attempts/retries" finding).
Callers reserve first, attempt the send, and release on failure, all within
one request — there is no separate "commit" step because the reservation
*is* the commit; a successful send simply never calls release.

`resolve_usage_period` is the usual way callers get the `limits`/`period_id`/
`period_end` this module's functions need, in one call.
"""

from datetime import datetime

from pydantic import BaseModel

from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage.metric_registry import resolve_consumption_keys
from sendlo_shared.utils import add_billing_period, utcnow

# Guards against a stuck key if a period-rollover job is ever late — the
# counter self-expires a day after the period it belongs to ends, which is
# harmless because a new period gets a new `period_id` (and therefore a new
# key) regardless. Not relied on for correctness, only for Redis memory
# hygiene.
_KEY_TTL_BUFFER_SECONDS = 24 * 60 * 60

# KEYS = one Redis key per metric being consumed together.
# ARGV = limit_1, qty_1, limit_2, qty_2, ..., limit_N, qty_N, ttl_seconds
# A limit of -1 means unlimited for that key (always passes). Returns 1 if
# every key was under its limit (and all were incremented), 0 otherwise (no
# key is touched on rejection — this is the "all-or-nothing" guarantee).
_CHECK_AND_CONSUME_SCRIPT = """
local n = #KEYS
local ttl = tonumber(ARGV[2 * n + 1])
for i = 1, n do
    local limit = tonumber(ARGV[2 * i - 1])
    local qty = tonumber(ARGV[2 * i])
    if limit >= 0 then
        local current = tonumber(redis.call('GET', KEYS[i])) or 0
        if current + qty > limit then
            return 0
        end
    end
end
for i = 1, n do
    local qty = tonumber(ARGV[2 * i])
    local new_val = redis.call('INCRBY', KEYS[i], qty)
    if new_val == qty then
        redis.call('EXPIRE', KEYS[i], ttl)
    end
end
return 1
"""

# KEYS = same set as the matching `check_and_consume` call.
# ARGV = qty_1, qty_2, ..., qty_N
# Floors each key at 0 (a release can never push a counter negative, e.g. if
# it races a concurrent period rollover that already reset the key).
_RELEASE_SCRIPT = """
local n = #KEYS
for i = 1, n do
    local qty = tonumber(ARGV[i])
    local current = tonumber(redis.call('GET', KEYS[i])) or 0
    local new_val = current - qty
    if new_val < 0 then
        new_val = 0
    end
    redis.call('SET', KEYS[i], new_val, 'KEEPTTL')
end
return 1
"""


class UsageGateResult(BaseModel):
    allowed: bool
    metric_keys: list[str]


def usage_counter_key(user_id: str, metric_key: str, period_id: str) -> str:
    return f"usage:{user_id}:{metric_key}:{period_id}"


def usage_period_id(period_start: datetime) -> str:
    """A stable id for the counter keys belonging to one usage period."""
    return period_start.strftime("%Y-%m-%dT%H%M%S")


def current_usage_period(now: datetime | None = None) -> tuple[datetime, datetime]:
    """The `(period_start, period_end)` every monthly-reset usage metric
    (`METRIC_REGISTRY`'s `reset="monthly"` entries) is tracked against —
    always a UTC calendar month, for every user, regardless of plan or
    billing interval.

    Usage & Limits Tracking, Phase 8: this is deliberately NOT anchored to
    `Subscription.current_period_start`/`current_period_end` (what an
    earlier pass of this module did, and what `EntitlementChangedEvent`'s
    `period_start`/`period_end` still carry for other purposes, e.g.
    "renews on X" UI). Three requirements a billing-cycle anchor cannot
    satisfy simultaneously, that a plain calendar anchor satisfies for
    free, with no rollover/upgrade/downgrade special-casing anywhere:

      - a YEARLY-billed plan's `monthly_*` limits must still reset every
        month, not once a year;
      - an immediate upgrade resets `current_period_start` fresh from now
        (see payment-service's `_mark_manual_renewed`, "forfeits remaining
        time") — that must NOT also hand the user a fresh, empty usage
        counter mid-month, i.e. usage carries over across upgrade/downgrade;
      - a downgrade must block against the new (lower) limit using the
        SAME already-accumulated count for the rest of this month, not
        reset it to 0 first.

    Since the period is independent of any subscription event, "rollover"
    needs no explicit trigger either — the next `check_and_consume` call
    (or the next usage-service ledger write) after the 1st simply lands on
    a new `period_id`/`UsagePeriod` row, lazily, the same way a Redis key
    that doesn't exist yet just means "zero so far."
    """
    now = now or utcnow()
    period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    period_end = add_billing_period(period_start, interval="MONTHLY")
    return period_start, period_end


async def check_and_consume(
    redis_client: RedisClient,
    *,
    user_id: str,
    metric_key: str,
    limits: dict[str, int],
    period_id: str,
    period_end: datetime,
    quantity: int = 1,
) -> UsageGateResult:
    """Atomically reserve `quantity` units of `metric_key` (and its total
    pool, if any) against `limits` (the caller's already-resolved effective
    limits — see `resolve_consumption_keys` for how a metric maps to the
    set of keys actually gated together). `limits` missing a key is treated
    as a hard 0 (deny), not unlimited — a metric absent from the caller's
    effective limits is a configuration gap, not a grant.
    """
    metric_keys = resolve_consumption_keys(metric_key)
    keys = [usage_counter_key(user_id, key, period_id) for key in metric_keys]
    ttl_seconds = max(int((period_end - utcnow()).total_seconds()) + _KEY_TTL_BUFFER_SECONDS, _KEY_TTL_BUFFER_SECONDS)

    argv: list[int] = []
    for key in metric_keys:
        argv.append(limits.get(key, 0))
        argv.append(quantity)
    argv.append(ttl_seconds)

    result = await redis_client.client.eval(_CHECK_AND_CONSUME_SCRIPT, len(keys), *keys, *argv)
    return UsageGateResult(allowed=bool(result), metric_keys=metric_keys)


async def release(
    redis_client: RedisClient,
    *,
    user_id: str,
    metric_key: str,
    period_id: str,
    quantity: int = 1,
) -> None:
    """Undo a successful `check_and_consume` reservation whose corresponding
    action (e.g. the Meta API call) then failed. Must be called with the
    exact same `metric_key`/`period_id`/`quantity` as the reservation it's
    undoing — same keys, same set.
    """
    metric_keys = resolve_consumption_keys(metric_key)
    keys = [usage_counter_key(user_id, key, period_id) for key in metric_keys]
    argv = [quantity] * len(keys)
    await redis_client.client.eval(_RELEASE_SCRIPT, len(keys), *keys, *argv)


async def resolve_usage_period(
    redis_client: RedisClient, user_id: str, *, free_tier_default_limits: dict[str, int]
) -> tuple[dict[str, int], str, datetime]:
    """Everything a `check_and_consume`/`release` call needs — `(limits,
    period_id, period_end)` — in one call. `limits` are the caller's
    current effective plan limits (`get_effective_limits`'s usual
    fail-open-to-free-tier behavior — an upgrade/downgrade is reflected
    immediately, the very next check). The period itself is always
    `current_usage_period()` — see that function's docstring for why.
    """
    limits = await get_effective_limits(redis_client, user_id, free_tier_default=free_tier_default_limits)
    period_start, period_end = current_usage_period()
    return limits, usage_period_id(period_start), period_end
