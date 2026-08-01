"""`GET /billing/health` — operational visibility for whoever's on call,
not creator-facing. Payment Service 2.0, post-Phase-5 addendum. Pure reads
(plus one best-effort live Razorpay probe); writes nothing.
"""

from datetime import timedelta

from app.core.config import Settings
from app.repositories.subscription_repository import SubscriptionRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.schemas.billing import BillingHealthResponse
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.utils import utcnow

# How many multiples of each worker's own poll interval before its oldest
# unhandled item is "stale" (the worker is probably stuck/down) rather than
# just "hasn't gotten to it yet this pass".
_STALE_MULTIPLIER = 5


class BillingHealthService:
    def __init__(
        self,
        *,
        webhook_event_repo: WebhookEventRepository,
        subscription_repo: SubscriptionRepository,
        razorpay: RazorpayProvider,
        settings: Settings,
    ) -> None:
        self._webhook_events = webhook_event_repo
        self._subscriptions = subscription_repo
        self._razorpay = razorpay
        self._settings = settings

    async def get_health(self) -> BillingHealthResponse:
        oldest_pending = await self._webhook_events.get_oldest_pending()
        oldest_pending_seconds = (utcnow() - oldest_pending.created_at).total_seconds() if oldest_pending else None
        outbox_stale_after = self._settings.outbox_poll_interval_seconds * _STALE_MULTIPLIER
        if oldest_pending_seconds is None:
            outbox_status = "idle"
        elif oldest_pending_seconds > outbox_stale_after:
            outbox_status = "stale"
        else:
            outbox_status = "healthy"

        subscription_stale_cutoff = utcnow() - timedelta(
            seconds=self._settings.subscription_worker_poll_interval_seconds * _STALE_MULTIPLIER
        )
        stale_manual_count = await self._subscriptions.count_stale_manual_active(cutoff=subscription_stale_cutoff)
        subscription_worker_status = "stale" if stale_manual_count > 0 else "healthy"

        failed_webhook_events = await self._webhook_events.count_failed()
        razorpay_reachable = await self._razorpay.ping()

        return BillingHealthResponse(
            outbox_worker_status=outbox_status,
            subscription_worker_status=subscription_worker_status,
            oldest_pending_webhook_event_seconds=oldest_pending_seconds,
            failed_webhook_events=failed_webhook_events,
            razorpay_reachable=razorpay_reachable,
        )
