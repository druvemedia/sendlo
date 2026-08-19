"""Response shapes for Gate 8's admin dashboard/analytics/health views
(`/internal/dashboard/*`). All three routes are pure aggregation — never
per-row payloads — so none of these carry anything close to `credential`,
`payload`, or other potentially-sensitive columns; see
`app/repositories/notification_delivery_repository.py`'s new count/stat
methods for the underlying grouped-count queries.
"""

from datetime import datetime

from pydantic import BaseModel


class NotificationDashboardOverviewResponse(BaseModel):
    rules_by_trigger_type: dict[str, int]
    templates_by_channel: dict[str, int]
    campaigns_by_status: dict[str, int]
    deliveries_by_status: dict[str, int]


class ChannelStatEntry(BaseModel):
    channel: str
    status: str
    count: int


class NotificationChannelStatsResponse(BaseModel):
    date_from: datetime | None = None
    date_to: datetime | None = None
    breakdown: list[ChannelStatEntry]


class NotificationHealthResponse(BaseModel):
    """`providers_configured` reports only whether each provider has the
    credentials it needs (booleans) — never the credential values
    themselves (plan §14 / Gate 8's explicit "never expose APNs/FCM/VAPID
    secrets" constraint). The backlog/overdue fields are the data-driven
    worker-health proxy described in `NotificationCampaignRepository.
    count_overdue_scheduled`'s docstring — this codebase has no real
    cross-service worker-heartbeat mechanism to report on directly."""

    providers_configured: dict[str, bool]
    pending_deliveries: int
    failed_deliveries: int
    oldest_pending_delivery_at: datetime | None
    overdue_scheduled_campaigns: int
