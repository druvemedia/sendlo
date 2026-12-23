"""Drains dispatchable `notification_deliveries` rows — the actual
render + provider-send step, per plan §13's retry/backoff design. Used by
`notification-dispatch-worker`.

State machine (not fully spelled out in the plan's §5 schema — decided
here, at implementation time): a row stays `PENDING` through every retry
attempt; `FAILED` is only ever reached once (permanent-provider-failure,
or the backoff schedule exhausted) and is always terminal until a human
retry (`POST /deliveries/{id}/retry`) resets it back to `PENDING` with
`attempts=0`. `SENDING`/`DELIVERED` are not used by Gate 2/3's EMAIL/IN_APP
paths — SMTP gives no delivery confirmation and an in-app DB write is
synchronous/immediate, and there is exactly one dispatch-worker replica in
this deployment, so an intermediate `SENDING` marker (crash-safety for
concurrent workers) isn't needed yet; both enum values stay defined for
channels/providers that do need them later (push, Gate 5).

Unified Notifications Phase 0 — reliability:
- The worker claims ONE row at a time (`claim_next`, `FOR UPDATE SKIP
  LOCKED`) and dispatches it in its own transaction, so several workers can
  run side by side and one row's outcome never rolls back another's: an
  email that was sent stays SENT even if a later push in the same tick fails.
- A row whose dispatch raises an unexpected exception is rolled back and then
  QUARANTINED (`quarantine`): FAILED with a safe reason naming only the
  exception type, never retried automatically (an admin can retry it). One
  poison row can no longer crash-loop the worker or block other channels.
- At-least-once remains for one case: a process killed after the provider
  accepted the message and before the row's transaction committed. That row is
  still PENDING and is sent again. In-app writes are idempotent on
  `delivery_id`; an email or push can arrive twice. A SENDING marker would
  trade that for rows stuck mid-send, which needs a reaper; not done.

Gate 3: adds the IN_APP channel via the SAME dispatch pipeline built in
Gate 2 — `_dispatch_one` gains one more `elif`, not a parallel code path.
Gate 5: PUSH the same way — one more `elif`, plus `device_tokens.is_valid`
maintenance (plan §12) that lives here because it's a dispatch-time
concern (a provider only tells you a token is dead when you actually try
to send to it), not a rules-engine concern.
"""

import contextlib
import uuid
from datetime import datetime, timedelta, timezone

from app.clients.auth_service_client import AuthServiceClient
from app.core.account_restriction import restriction_gate
from app.core.config import Settings
from app.models.enums import Channel, DeliveryStatus, Platform
from app.models.notification_delivery import NotificationDelivery
from app.providers.base import EmailProvider, ProviderResult, PushProvider
from app.providers.in_app import InAppProvider
from app.repositories.device_token_repository import DeviceTokenRepository
from app.repositories.notification_delivery_repository import NotificationDeliveryRepository
from app.repositories.notification_template_version_repository import NotificationTemplateVersionRepository
from app.repositories.purged_subject_repository import PurgedSubjectRepository
from app.services.email_renderer import render_email
from app.services.in_app_renderer import render_in_app
from app.services.push_renderer import render_push
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.delivery_dispatch_service")

_PUSH_PROVIDER_NAMES = {Platform.IOS: "apns", Platform.ANDROID: "fcm", Platform.WEB: "webpush"}

# Unified Notifications Phase 2 (E1): the reason stored on a PUSH row suppressed because push delivery is
# switched off (`NOTIFICATIONS_PUSH_ENABLED`). Also written by the rules engine.
PUSH_DISABLED_REASON = "push delivery disabled (NOTIFICATIONS_PUSH_ENABLED is off)"


class DeliveryDispatchService:
    def __init__(
        self,
        *,
        settings: Settings,
        delivery_repo: NotificationDeliveryRepository,
        version_repo: NotificationTemplateVersionRepository,
        auth_client: AuthServiceClient,
        email_provider: EmailProvider,
        in_app_provider: InAppProvider,
        device_token_repo: DeviceTokenRepository,
        push_providers: dict[Platform, PushProvider],
        purged_subject_repo: PurgedSubjectRepository | None = None,
    ) -> None:
        self._settings = settings
        self._deliveries = delivery_repo
        # H1 / M-1: same session as the deliveries (and the in-app rows the in-app provider writes).
        self._purged_subjects = purged_subject_repo or PurgedSubjectRepository(delivery_repo.session)
        self._versions = version_repo
        self._auth_client = auth_client
        self._email_provider = email_provider
        self._in_app_provider = in_app_provider
        self._device_tokens = device_token_repo
        self._push_providers = push_providers
        # R2: (user id, in-app notification id) for each in-app row this service CREATED (not a duplicate of an
        # earlier attempt). Not published here: the caller publishes them once the transaction has committed
        # (`take_created_in_app`), so a rolled-back write is never announced.
        self._created_in_app: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def claim_next(
        self, *, channel: Channel, restricted_user_ids: set[str] | None, exclude_ids: set[uuid.UUID] | None = None
    ) -> NotificationDelivery | None:
        return await self._deliveries.claim_next_dispatchable(
            channel=channel, restricted_user_ids=restricted_user_ids, exclude_ids=exclude_ids
        )

    async def dispatch_claimed(self, delivery: NotificationDelivery) -> None:
        await self._dispatch_one(delivery)

    def take_created_in_app(self) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """R2: the in-app notifications created since the last call, as (user id, notification id), and forget
        them. Call only after the transaction that wrote them has committed."""
        created, self._created_in_app = self._created_in_app, []
        return created

    async def quarantine(self, *, delivery_id: uuid.UUID, error_type: str) -> bool:
        """Marks a PENDING row FAILED after an unexpected dispatch exception.
        Called in a NEW transaction (the failed one was rolled back). Returns
        False when the row is gone or no longer PENDING."""
        delivery = await self._deliveries.get_for_update(delivery_id)
        if delivery is None or delivery.status != DeliveryStatus.PENDING:
            return False
        delivery.attempts += 1
        self._mark_permanent_failure(delivery, f"quarantined: unexpected {error_type} during dispatch")
        await self._deliveries.save(delivery)
        return True

    async def dispatch_batch(self, *, channel: Channel, limit: int) -> int:
        # Sendlo V1.1 §5.7: never notify a user with an open account-deletion
        # request (campaigns, rules); UNKNOWN → admin-recipient rows only.
        restricted = await restriction_gate.restricted_set()
        if restricted is None:
            logger.warning("delivery_dispatch_service.user_deliveries_deferred_restriction_unknown")
        deliveries = await self._deliveries.list_dispatchable(
            channel=channel, limit=limit, restricted_user_ids=restricted, lock=True
        )
        for delivery in deliveries:
            await self._dispatch_one(delivery)
        return len(deliveries)

    async def _dispatch_one(self, delivery: NotificationDelivery) -> None:
        # H1 / M-1: a delivery loaded before its recipient was purged must not send, nor write an in-app row, after it.
        # Shared advisory lock + check in this transaction: a purge either committed first (marker seen) or waits for
        # this transaction and then deletes what it wrote.
        if await self._purged_subjects.is_purged(delivery.recipient_user_id):
            logger.info("delivery_dispatch_service.dropped_purged_subject", extra={"delivery_id": str(delivery.id)})
            return
        # Unified Notifications Phase 2 (E1): with push switched off, a PUSH row that is still PENDING (written
        # before the switch went off, or reset by an admin retry) is suppressed here, before any token or provider
        # is touched. Not an attempt, and terminal: it is never sent later.
        if delivery.channel == Channel.PUSH and not self._settings.notifications_push_enabled:
            delivery.status = DeliveryStatus.SUPPRESSED
            delivery.last_error = PUSH_DISABLED_REASON
            delivery.next_retry_at = None
            await self._deliveries.save(delivery)
            logger.info("delivery_dispatch_service.push_disabled_suppressed", extra={"delivery_id": str(delivery.id)})
            return
        delivery.attempts += 1

        version = await self._versions.get_by_id(delivery.template_version_id) if delivery.template_version_id else None
        if version is None:
            self._mark_permanent_failure(delivery, "template version no longer exists")
            await self._deliveries.save(delivery)
            return

        if delivery.channel == Channel.EMAIL:
            result = await self._dispatch_email(delivery=delivery, content=version.content)
        elif delivery.channel == Channel.IN_APP:
            result = await self._dispatch_in_app(delivery=delivery, content=version.content)
        elif delivery.channel == Channel.PUSH:
            result = await self._dispatch_push(delivery=delivery, content=version.content)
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

    async def _dispatch_in_app(self, *, delivery: NotificationDelivery, content: dict) -> ProviderResult:
        if delivery.recipient_user_id is None:
            # Only a test-send (recipient_admin_user_id set instead) could
            # ever reach here with no recipient_user_id — not a real
            # dispatch-worker scenario today (no in-app test-send path
            # exists, per Gate 3's explicit scope), but fail permanently
            # rather than crash if it ever does.
            return ProviderResult(success=False, error="delivery has no recipient_user_id", retryable=False)

        title, body, icon_url, action_url = render_in_app(content=content, variables=delivery.variables)
        delivery.provider = "database"
        result = await self._in_app_provider.send(
            user_id=delivery.recipient_user_id, notification_key=delivery.notification_key, delivery_id=delivery.id,
            title=title, body=body, icon_url=icon_url, action_url=action_url,
        )
        # `provider_message_id` is the new row's id; `None` means the row already existed (a re-run of this
        # delivery), which was announced, if at all, when it was first written.
        if result.success and result.provider_message_id:
            with contextlib.suppress(ValueError):
                self._created_in_app.append((delivery.recipient_user_id, uuid.UUID(result.provider_message_id)))
        return result

    async def _dispatch_push(self, *, delivery: NotificationDelivery, content: dict) -> ProviderResult:
        if delivery.device_token_id is None:
            # Only the rules engine's PUSH fan-out ever sets this; a PUSH
            # row without it is unreachable in practice, but fail
            # permanently rather than crash if it ever happens.
            return ProviderResult(success=False, error="delivery has no device_token_id", retryable=False)

        device_token = await self._device_tokens.get_by_id(delivery.device_token_id)
        if device_token is None or not device_token.is_valid:
            # The token was valid when the rules engine fanned out to it
            # but went invalid (or was deleted) before dispatch caught up —
            # a real race, handled the same way as any other permanent
            # per-device failure: no provider call, no retry.
            return ProviderResult(success=False, error="device token no longer valid", retryable=False)

        provider = self._push_providers.get(device_token.platform)
        if provider is None:
            return ProviderResult(
                success=False, error=f"no push provider wired for platform {device_token.platform.value}",
                retryable=True,
            )

        title, body, deep_link, image_url = render_push(content=content, variables=delivery.variables)
        delivery.provider = _PUSH_PROVIDER_NAMES[device_token.platform]
        credential = dict(device_token.credential)
        if device_token.platform == Platform.IOS and device_token.apns_environment:
            # Unified Notifications Phase 0: per-device APNs host (sandbox / production).
            credential["environment"] = device_token.apns_environment
        result = await provider.send(
            credential=credential, title=title, body=body,
            data={"deep_link": deep_link, "image_url": image_url, "notification_key": delivery.notification_key},
        )

        if result.success:
            device_token.last_used_at = datetime.now(timezone.utc)
            await self._device_tokens.save(device_token)
        elif not result.retryable:
            # Plan §12: a provider-confirmed invalid/unregistered/expired
            # token flips `is_valid=False` here — retained for audit, never
            # deleted (same "flag, don't erase" convention as the model's
            # own docstring documents).
            device_token.is_valid = False
            await self._device_tokens.save(device_token)

        return result

    def _mark_permanent_failure(self, delivery: NotificationDelivery, error: str | None) -> None:
        delivery.status = DeliveryStatus.FAILED
        delivery.failed_at = datetime.now(timezone.utc)
        delivery.last_error = error
        delivery.next_retry_at = None
        logger.warning(
            "delivery_dispatch_service.permanent_failure",
            extra={"delivery_id": str(delivery.id), "attempts": delivery.attempts, "error": error},
        )
