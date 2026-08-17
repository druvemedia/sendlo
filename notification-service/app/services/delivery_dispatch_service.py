"""Drains dispatchable `notification_deliveries` rows — the actual
render + provider-send step, per plan §13's retry/backoff design. Used by
`notification-dispatch-worker`.

State machine (not fully spelled out in the plan's §5 schema — decided
here, at implementation time): a row stays `PENDING` through every retry
attempt; `FAILED` is only ever reached once (permanent-provider-failure,
or the backoff schedule exhausted) and is always terminal until a human
retry (`POST /deliveries/{id}/retry`) resets it back to `PENDING` with
`attempts=0`. `SENDING`/`DELIVERED` are not used by Gate 2's EMAIL-only
path — SMTP gives no delivery confirmation, and there is exactly one
dispatch-worker replica in this deployment, so an intermediate `SENDING`
marker (crash-safety for concurrent workers) isn't needed yet; both enum
values stay defined for channels/providers that do need them later.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.clients.auth_service_client import AuthServiceClient
from app.core.config import Settings
from app.models.enums import Channel, DeliveryStatus
from app.models.notification_delivery import NotificationDelivery
from app.providers.base import EmailProvider, ProviderResult
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.services.email_renderer import render_email
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.delivery_dispatch_service")


class DeliveryDispatchService:
    def __init__(
        self,
        *,
        settings: Settings,
        delivery_repo: NotificationDeliveryRepository,
        version_repo: NotificationTemplateVersionRepository,
        auth_client: AuthServiceClient,
        email_provider: EmailProvider,
    ) -> None:
        self._settings = settings
        self._deliveries = delivery_repo
        self._versions = version_repo
        self._auth_client = auth_client
        self._email_provider = email_provider

    async def dispatch_batch(self, *, channel: Channel, limit: int) -> int:
        deliveries = await self._deliveries.list_dispatchable(channel=channel, limit=limit)
        for delivery in deliveries:
            await self._dispatch_one(delivery)
        return len(deliveries)

    async def _dispatch_one(self, delivery: NotificationDelivery) -> None:
        delivery.attempts += 1

        version = await self._versions.get_by_id(delivery.template_version_id) if delivery.template_version_id else None
        if version is None:
            self._mark_permanent_failure(delivery, "template version no longer exists")
            await self._deliveries.save(delivery)
            return

        if delivery.channel == Channel.EMAIL:
            result = await self._dispatch_email(delivery=delivery, content=version.content)
        else:
            self._mark_permanent_failure(delivery, f"no provider wired for channel {delivery.channel.value} yet")
            await self._deliveries.save(delivery)
            return

        if result.success:
            delivery.status = DeliveryStatus.SENT
            delivery.sent_at = datetime.now(timezone.utc)
            delivery.provider_message_id = result.provider_message_id
            delivery.last_error = None
            delivery.next_retry_at = None
            logger.info(
                "delivery_dispatch_service.sent",
                extra={"delivery_id": str(delivery.id), "channel": delivery.channel.value, "attempts": delivery.attempts},
            )
        elif result.retryable and delivery.attempts < len(self._settings.notification_retry_backoff_seconds):
            delay_seconds = self._settings.notification_retry_backoff_seconds[delivery.attempts]
            delivery.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
            delivery.last_error = result.error
            logger.info(
                "delivery_dispatch_service.will_retry",
                extra={
                    "delivery_id": str(delivery.id), "attempts": delivery.attempts, "delay_seconds": delay_seconds,
                    "error": result.error,
                },
            )
        else:
            self._mark_permanent_failure(delivery, result.error)

        await self._deliveries.save(delivery)

    async def _dispatch_email(self, *, delivery: NotificationDelivery, content: dict) -> ProviderResult:
        contact = await self._auth_client.get_contact_info(delivery.recipient_user_id)
        if contact is None or not contact.get("email"):
            return ProviderResult(success=False, error="could not resolve recipient email", retryable=True)

        subject, html_body, text_body = render_email(content=content, variables=delivery.variables)
        delivery.provider = "smtp"
        return await self._email_provider.send(
            to=contact["email"], subject=subject, html_body=html_body, text_body=text_body
        )

    def _mark_permanent_failure(self, delivery: NotificationDelivery, error: str | None) -> None:
        delivery.status = DeliveryStatus.FAILED
        delivery.failed_at = datetime.now(timezone.utc)
        delivery.last_error = error
        delivery.next_retry_at = None
        logger.warning(
            "delivery_dispatch_service.permanent_failure",
            extra={"delivery_id": str(delivery.id), "attempts": delivery.attempts, "error": error},
        )
