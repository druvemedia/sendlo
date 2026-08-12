"""Response shapes for `GET /usage`, `GET /usage/{metric}`, and their
admin-scoped `/internal/usage/*` counterparts (Usage & Limits Tracking,
Phases 9-10). All four share the same per-metric shape - the only
difference between the creator and admin routes is whose `user_id` is
being read, and the platform route aggregates `used` across every user
instead of reading one user's limit at all.
"""

from datetime import datetime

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
