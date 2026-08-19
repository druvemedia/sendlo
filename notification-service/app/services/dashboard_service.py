"""Gate 8 — read-only aggregation for the admin dashboard/analytics/health
views (`/internal/dashboard/*`). Every method here is a small, fixed
number of already-cheap grouped-count queries (see the repository methods
each one calls) — never a per-row scan or an N+1 loop over campaigns/
deliveries/users.
"""

from datetime import datetime, timezone

from app.core.config import Settings
from app.providers.base import PushProvider
from app.providers.email_smtp import SmtpEmailProvider
from app.repositories.notification_campaign_repository import NotificationCampaignRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_rule_repository import NotificationRuleRepository
from app.repositories.notification_template_repository import NotificationTemplateRepository
from app.schemas.admin_dashboard import (
    ChannelStatEntry,
    NotificationChannelStatsResponse,
    NotificationDashboardOverviewResponse,
    NotificationHealthResponse,
)

# How long a SCHEDULED campaign can sit past its `scheduled_for` before it's
# reported as "the campaign loop looks stalled" — a multiple of the loop's
# own poll cadence (`notification_campaign_poll_interval_seconds`, 15s by
# default) rather than a hardcoded wall-clock number, so the threshold
# scales automatically if that cadence is ever retuned. 20x gives a ~5min
# default grace period, generous enough to absorb a single slow batch
# without false-alarming.
_OVERDUE_POLL_MULTIPLE = 20


class DashboardService:
    def __init__(
        self,
        *,
        settings: Settings,
        rule_repo: NotificationRuleRepository,
        template_repo: NotificationTemplateRepository,
        campaign_repo: NotificationCampaignRepository,
        delivery_repo: NotificationDeliveryRepository,
        email_provider: SmtpEmailProvider,
        push_providers: dict,
    ) -> None:
        self._settings = settings
        self._rules = rule_repo
        self._templates = template_repo
        self._campaigns = campaign_repo
        self._deliveries = delivery_repo
        self._email_provider = email_provider
        self._push_providers: dict[object, PushProvider] = push_providers

    async def get_overview(self) -> NotificationDashboardOverviewResponse:
        return NotificationDashboardOverviewResponse(
            rules_by_trigger_type=await self._rules.count_by_trigger_type(),
            templates_by_channel=await self._templates.count_by_channel(),
            campaigns_by_status=await self._campaigns.count_by_status(),
            deliveries_by_status=await self._deliveries.count_by_status(),
        )

    async def get_channel_stats(
        self, *, date_from: datetime | None = None, date_to: datetime | None = None
    ) -> NotificationChannelStatsResponse:
        rows = await self._deliveries.count_by_channel_and_status(date_from=date_from, date_to=date_to)
        return NotificationChannelStatsResponse(
            date_from=date_from,
            date_to=date_to,
            breakdown=[ChannelStatEntry(channel=channel, status=status, count=count) for channel, status, count in rows],
        )

    async def get_health(self) -> NotificationHealthResponse:
        backlog = await self._deliveries.get_backlog_stats()
        overdue_after_seconds = self._settings.notification_campaign_poll_interval_seconds * _OVERDUE_POLL_MULTIPLE
        overdue_scheduled = await self._campaigns.count_overdue_scheduled(
            now=datetime.now(timezone.utc), overdue_after_seconds=overdue_after_seconds,
        )
        providers_configured = {
            "email": self._email_provider.is_configured(),
            **{platform.value.lower(): provider.is_configured() for platform, provider in self._push_providers.items()},
        }
        return NotificationHealthResponse(
            providers_configured=providers_configured,
            pending_deliveries=backlog["pending_count"],
            failed_deliveries=backlog["failed_count"],
            oldest_pending_delivery_at=backlog["oldest_pending_created_at"],
            overdue_scheduled_campaigns=overdue_scheduled,
        )
