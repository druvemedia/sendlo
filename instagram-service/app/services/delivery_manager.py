"""Orchestrates one DM delivery attempt: eligibility -> rate limit ->
send -> record outcome -> publish `DMSentEvent`. Composes (doesn't
reimplement) `EligibilityChecker`, `MetaRateLimiter`, `InstagramGraphClient`,
and `MessageDeliveryRepository` — same "one orchestrator, narrow
single-purpose collaborators" shape as automation-service's
`AutomationService` in Milestone 7.
"""

from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.message_delivery import MessageDelivery
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.services.eligibility_checker import EligibilityChecker
from app.services.graph_client import InstagramGraphClient
from app.services.rate_limiter import MetaRateLimiter
from sendlo_shared.event_bus import DMSentEvent, EventPublisher
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds

logger = get_logger("instagram-service.delivery_manager")


class DeliveryManager:
    def __init__(
        self,
        *,
        settings: Settings,
        delivery_repo: MessageDeliveryRepository,
        account_repo: InstagramAccountRepository,
        eligibility_checker: EligibilityChecker,
        rate_limiter: MetaRateLimiter,
        graph_client: InstagramGraphClient,
        event_publisher: EventPublisher,
    ) -> None:
        self._settings = settings
        self._deliveries = delivery_repo
        self._accounts = account_repo
        self._eligibility = eligibility_checker
        self._rate_limiter = rate_limiter
        self._graph = graph_client
        self._events = event_publisher

    async def attempt_delivery(self, delivery: MessageDelivery) -> None:
        if not self._eligibility.is_eligible(comment_created_at=delivery.comment_created_at):
            # Time only moves forward — once outside the messaging window,
            # it never comes back into it. No point scheduling a retry.
            await self._give_up(delivery, error="Outside Meta's messaging window")
            return

        account = await self._accounts.get_by_id(delivery.instagram_account_id)
        if account is None or not account.connected:
            await self._give_up(delivery, error="Instagram account not found or disconnected")
            return

        if await self._rate_limiter.is_rate_limited(
            instagram_account_id=delivery.instagram_account_id, user_id=delivery.user_id
        ):
            await self._retry_later(delivery, error="Meta API rate limit reached")
            return

        try:
            meta_message_id = await self._graph.send_dm(
                instagram_user_id=account.instagram_user_id,
                recipient_id=delivery.recipient_id,
                message=delivery.message,
                page_access_token=account.access_token,
            )
        except ExternalServiceException as exc:
            await self._retry_later(delivery, error=str(exc))
            return

        await self._deliveries.mark_sent(delivery, meta_message_id=meta_message_id)
        await self._events.publish(
            DMSentEvent(
                automation_id=str(delivery.automation_id),
                user_id=str(delivery.user_id),
                instagram_account_id=str(delivery.instagram_account_id),
                recipient_id=delivery.recipient_id,
                delivery_id=str(delivery.id),
                meta_message_id=meta_message_id,
                success=True,
            )
        )
        logger.info(
            "delivery.sent",
            extra={"delivery_id": str(delivery.id), "automation_id": str(delivery.automation_id)},
        )

    async def _retry_later(self, delivery: MessageDelivery, *, error: str) -> None:
        attempt_number = delivery.attempts + 1
        if attempt_number >= self._settings.delivery_max_attempts:
            await self._give_up(delivery, error=error)
            return

        delay = capped_exponential_backoff_seconds(attempt_number)
        next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        await self._deliveries.schedule_retry(delivery, error=error, next_retry_at=next_retry_at)
        logger.warning(
            "delivery.retry_scheduled",
            extra={"delivery_id": str(delivery.id), "attempt": attempt_number, "retry_in_seconds": delay},
        )

    async def _give_up(self, delivery: MessageDelivery, *, error: str) -> None:
        await self._deliveries.mark_failed(delivery, error=error)
        await self._events.publish(
            DMSentEvent(
                automation_id=str(delivery.automation_id),
                user_id=str(delivery.user_id),
                instagram_account_id=str(delivery.instagram_account_id),
                recipient_id=delivery.recipient_id,
                delivery_id=str(delivery.id),
                success=False,
                error_message=error,
            )
        )
        logger.error(
            "delivery.failed_permanently",
            extra={"delivery_id": str(delivery.id), "error": error},
        )
