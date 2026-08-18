"""Response shapes for `GET /usage`, `GET /usage/{metric}`, and their
admin-scoped `/internal/usage/*` counterparts (Usage & Limits Tracking,
Phases 9-10). All four share the same per-metric shape - the only
difference between the creator and admin routes is whose `user_id` is
being read, and the platform route aggregates `used` across every user
instead of reading one user's limit at all.
"""

import uuid
from datetime import date, datetime

from pydantic import BaseModel


class UsageMetricSummary(BaseModel):
    """One `sendlo_shared.usage.METRIC_REGISTRY` usage-type metric's state
    for the current usage period. `limit`/`remaining` are `-1` for an
    unlimited plan (mirrors the registry-wide `-1` sentinel convention -
    never a sentinel `None` a client would have to special-case)."""

    metric: str
    label: str
    unit: str
    used: int
    limit: int
    remaining: int
    period_start: datetime
    period_end: datetime


class UsageSummaryResponse(BaseModel):
    metrics: list[UsageMetricSummary]


class PlatformMetricSummary(BaseModel):
    """One metric's total consumption across every user for the current
    usage period - no per-user limit concept, since different users are on
    different plans."""

    metric: str
    label: str
    unit: str
    used: int
    period_start: datetime
    period_end: datetime


class PlatformUsageResponse(BaseModel):
    metrics: list[PlatformMetricSummary]


class PlatformMetricHistoryPoint(BaseModel):
    """Super Admin Control Plane project, Part J3: one metric's total
    consumption on one UTC calendar day, across every user — sourced
    directly from `usage.usage_ledger` at request time (LIVE tier), not a
    precomputed rollup. A day with zero consumption for a metric that has
    activity on other days is simply absent, not a zero-valued row —
    callers building a trend chart should treat a missing (day, metric)
    pair as zero."""

    day: date
    metric: str
    label: str
    unit: str
    used: int


class UsageThresholdHit(BaseModel):
    """Notification Platform project, Gate 6: one user's one metric having
    crossed the caller-supplied threshold percentage of their effective
    limit for the CURRENT usage period. `period_start` is included because
    it is the scheduled check's dedup-key ingredient (see `notification-
    service/app/services/scheduled_checks.py`) — the same user crossing
    the same metric's threshold again within the SAME period must not
    re-notify; a new period (new `period_start`) is a fresh opportunity
    to notify."""

    user_id: uuid.UUID
    metric: str
    used: int
    limit: int
    percent: float
    period_start: datetime
