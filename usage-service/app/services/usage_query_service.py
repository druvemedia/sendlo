"""Usage & Limits Tracking, Phase 9: read-side queries for `GET /usage`/
`GET /usage/{metric}` (creator-facing) and Phase 10's `/internal/usage/*`
(admin-facing) - all built on the same two primitives every enforcement
path already uses, so this can never drift from what's actually being
counted/blocked:

  - `sendlo_shared.entitlement.get_effective_limits` for the limit (same
    fail-open-to-free-tier behavior as everywhere else).
  - `sendlo_shared.usage.current_usage_period` for the period boundaries,
    and `UsageLedgerRepository.sum_for_period` for what's been consumed so
    far this period - the durable ledger, never the Redis counters
    themselves (this is a read API, not the enforcement hot path).

A brand-new user (or one with zero activity yet this month) has no
`UsagePeriod` row at all - reads as `used=0` against the current period's
bounds rather than 404ing or lazily creating a row (a GET must not have
side effects).
"""

import uuid
from datetime import date

from app.core.free_tier import FREE_TIER_LIMITS
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.schemas.usage import PlatformMetricHistoryPoint, PlatformMetricSummary, UsageMetricSummary
from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import METRIC_REGISTRY, current_usage_period, get_metric


def _remaining(*, limit: int, used: int) -> int:
    if limit < 0:
        return -1
    return max(limit - used, 0)


class UsageQueryService:
    def __init__(
        self, *, period_repo: UsagePeriodRepository, ledger_repo: UsageLedgerRepository, redis_client: RedisClient
    ) -> None:
        self._periods = period_repo
        self._ledger = ledger_repo
        self._redis = redis_client

    async def _used_this_period(self, user_id: uuid.UUID, metric: str) -> int:
        period = await self._periods.get_current_for_user(user_id)
        if period is None:
            return 0
        return await self._ledger.sum_for_period(usage_period_id=period.id, metric=metric)

    async def get_summary(self, user_id: uuid.UUID) -> list[UsageMetricSummary]:
        limits = await get_effective_limits(self._redis, str(user_id), free_tier_default=FREE_TIER_LIMITS)
        period_start, period_end = current_usage_period()

        summaries = []
        for definition in METRIC_REGISTRY.values():
            if definition.type != "usage":
                continue
            used = await self._used_this_period(user_id, definition.key)
            limit = limits.get(definition.key, 0)
            summaries.append(
                UsageMetricSummary(
                    metric=definition.key,
                    label=definition.label,
                    unit=definition.unit,
                    used=used,
                    limit=limit,
                    remaining=_remaining(limit=limit, used=used),
                    period_start=period_start,
                    period_end=period_end,
                )
            )
        return summaries

    async def get_platform_history(
        self, *, date_from: date, date_to: date
    ) -> list[PlatformMetricHistoryPoint]:
        """Super Admin Control Plane project, Part J3: daily platform-wide
        usage trend for the window, sourced directly from the ledger (see
        `UsageLedgerRepository.sum_by_day_in_range`'s docstring for why this
        is a live query rather than a new rollup table)."""
        rows = await self._ledger.sum_by_day_in_range(date_from=date_from, date_to=date_to)
        points = []
        for day, metric_key, used in rows:
            definition = get_metric(metric_key)
            if definition is None or definition.type != "usage":
                continue
            points.append(
                PlatformMetricHistoryPoint(
                    day=day, metric=definition.key, label=definition.label, unit=definition.unit, used=used
                )
            )
        return points

    async def get_metric(self, user_id: uuid.UUID, metric: str) -> UsageMetricSummary:
        definition = get_metric(metric)
        if definition is None or definition.type != "usage":
            raise NotFoundException(f"Unknown usage metric: {metric!r}")

        limits = await get_effective_limits(self._redis, str(user_id), free_tier_default=FREE_TIER_LIMITS)
        period_start, period_end = current_usage_period()
        used = await self._used_this_period(user_id, metric)
        limit = limits.get(metric, 0)

        return UsageMetricSummary(
            metric=definition.key,
            label=definition.label,
            unit=definition.unit,
            used=used,
            limit=limit,
            remaining=_remaining(limit=limit, used=used),
            period_start=period_start,
            period_end=period_end,
        )

    async def get_platform_summary(self) -> list[PlatformMetricSummary]:
        period_start, period_end = current_usage_period()
        totals = await self._ledger.sum_for_current_periods()

        summaries = []
        for definition in METRIC_REGISTRY.values():
            if definition.type != "usage":
                continue
            summaries.append(
                PlatformMetricSummary(
                    metric=definition.key,
                    label=definition.label,
                    unit=definition.unit,
                    used=totals.get(definition.key, 0),
                    period_start=period_start,
                    period_end=period_end,
                )
            )
        return summaries
