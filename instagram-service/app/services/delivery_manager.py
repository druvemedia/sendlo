"""Orchestrates one DM delivery attempt: eligibility -> rate limit ->
send -> record outcome -> publish `DMSentEvent`. Composes (doesn't
reimplement) `EligibilityChecker`, `MetaRateLimiter`, `InstagramGraphClient`,
and `MessageDeliveryRepository` — same "one orchestrator, narrow
single-purpose collaborators" shape as automation-service's
`AutomationService` in Milestone 7.

`send_dm_now` (Milestone 4) is the reusable core: eligibility -> account
lookup -> rate limit -> the actual Meta call, raising on failure rather than
recording an outcome. `attempt_delivery` (the legacy `MessageDelivery` path)
and the workflow engine's `SendDMExecutor` both call it — outcome
bookkeeping differs by caller (`MessageDelivery` rows + `DMSentEvent` here;
`WorkflowExecutionStep` state + `WorkflowStepFailedEvent` there), so that
part stays each caller's own responsibility, not this method's. This is
exactly why `SendDMExecutor` routes through `DeliveryManager` instead of
`InstagramGraphClient` directly — token/account lookup, eligibility, and
rate-limiting are real behavior worth not duplicating, not just plumbing.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.message_delivery import MessageDelivery
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.services.eligibility_checker import EligibilityChecker
from app.services.exceptions import AccountUnavailable, DeliveryIneligible, MetaRateLimited
from app.services.graph_client import InstagramGraphClient
from app.services.meta_call_guard import MetaCallGuard
from app.services.rate_limiter import MetaRateLimiter
from sendlo_shared.cache import WatermarkConfig
from sendlo_shared.event_bus import DMSentEvent, EventPublisher
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import capped_exponential_backoff_seconds
from sendlo_shared.watermark import get_watermark_config

logger = get_logger("instagram-service.delivery_manager")

# Payment Service 2.0.2: the fallback applied whenever `payment-service`
# has never told us otherwise about a sender — no confirmed active paid
# entitlement structurally *is* Free tier (a Free user never has a
# `Subscription` row, so never populates the watermark cache at all), and
# Free tier's product intent is watermark-on. A small, deliberately
# duplicated constant against `payment-service`'s own
# `DEFAULT_FREE_TIER_FEATURES["branding"]["watermark"]`
# (`payment-service/app/core/config.py`) — the free tier's defaults are
# already a static, deploy-time constant with no runtime source of truth
# to fetch from, so this isn't a new kind of staleness risk. Keep the two
# in sync if either ever changes.
_FREE_TIER_WATERMARK = WatermarkConfig(
    enabled=True, type="text", text="Powered by Sendlo", position="footer",
)
_WATERMARK_SEPARATOR = "\n\n"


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
        redis_client: RedisClient,
    ) -> None:
        self._settings = settings
        self._deliveries = delivery_repo
        self._eligibility = eligibility_checker
        self._guard = MetaCallGuard(account_repo=account_repo, rate_limiter=rate_limiter)
        self._graph = graph_client
        self._events = event_publisher
        self._redis = redis_client

    async def _apply_watermark(self, *, user_id: uuid.UUID, message: str) -> str:
        """Payment Service 2.0.2: append/prepend the sending creator's plan
        watermark, if any. Reads a Redis cache materialized by
        `watermark_cache_consumer` from `EntitlementChangedEvent` — never a
        synchronous call to payment-service on this, the highest-frequency
        send path in the product. `type: "image"` is a deliberate no-op —
        `Plan.features.branding.watermark.image`/`.size`/`.opacity` are
        forward-compatible reserved fields with no behavior built yet
        (Payment Service 2.0.1's own framing), not this pass's scope.
        """
        config = await get_watermark_config(self._redis, str(user_id), free_tier_default=_FREE_TIER_WATERMARK)
        if not config.enabled or config.type != "text" or not config.text:
            return message
        if config.position in ("header", "prefix"):
            return f"{config.text}{_WATERMARK_SEPARATOR}{message}"
        return f"{message}{_WATERMARK_SEPARATOR}{config.text}"

    async def send_dm_now(
        self,
        *,
        instagram_account_id: uuid.UUID,
        user_id: uuid.UUID,
        comment_id: str,
        comment_created_at: datetime,
        message: str,
        buttons: list[dict] | None = None,
    ) -> str:
        """Eligibility -> account lookup -> rate limit -> the actual Meta
        call. Returns the sent message's `meta_message_id`. Raises
        `DeliveryIneligible`/`AccountUnavailable`/`MetaRateLimited` or
        lets `InstagramGraphClient`'s `ExternalServiceException` propagate —
        never records an outcome itself (see the module docstring).
        """
        if not self._eligibility.is_eligible(comment_created_at=comment_created_at):
            # Time only moves forward — once outside the messaging window,
            # it never comes back into it. No point scheduling a retry.
            raise DeliveryIneligible("Outside Meta's messaging window")

        account = await self._guard.ensure_can_call(instagram_account_id=instagram_account_id, user_id=user_id)
        message = await self._apply_watermark(user_id=user_id, message=message)

        return await self._graph.send_dm(
            instagram_user_id=account.instagram_user_id,
            comment_id=comment_id,
            message=message,
            access_token=account.access_token,
            buttons=buttons,
        )

    async def send_message_now(
        self,
        *,
        instagram_account_id: uuid.UUID,
        user_id: uuid.UUID,
        recipient_id: str,
        message: str,
        buttons: list[dict] | None = None,
    ) -> str:
        """The Send-API counterpart to `send_dm_now`, for a SEND_DM step
        running after a real conversation has already opened (see
        `SendDMExecutor`). No `EligibilityChecker` call — that checker
        models Private Reply's 7-day-from-comment window specifically;
        the Send API's real constraint (a 24h window from the recipient's
        *last* message) isn't tracked yet, so this relies on Meta's own
        real-time rejection rather than duplicating logic not actually
        modeled here.
        """
        account = await self._guard.ensure_can_call(instagram_account_id=instagram_account_id, user_id=user_id)
        message = await self._apply_watermark(user_id=user_id, message=message)

        return await self._graph.send_message(
            instagram_user_id=account.instagram_user_id,
            buttons=buttons,
            recipient_id=recipient_id,
            message=message,
            access_token=account.access_token,
        )

    async def attempt_delivery(self, delivery: MessageDelivery) -> None:
        try:
            meta_message_id = await self.send_dm_now(
                instagram_account_id=delivery.instagram_account_id,
                user_id=delivery.user_id,
                comment_id=delivery.comment_id,
                comment_created_at=delivery.comment_created_at,
                message=delivery.message,
            )
        except (DeliveryIneligible, AccountUnavailable) as exc:
            await self._give_up(delivery, error=str(exc))
            return
        except MetaRateLimited as exc:
            await self._retry_later(delivery, error=str(exc))
            return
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
