"""DB-polling worker that renders + calls the channel provider for every
`PENDING` `notification_deliveries` row whose backoff window has elapsed
(plan §7/§13) — the actual outbox drain, same DB-polling shape as
`subscription_worker`.

Gate 2 dispatches EMAIL (SMTP provider, retry/backoff on transient
failure, permanent failure on a bad recipient/credentials or exhausted
retries). Gate 3 adds IN_APP (a direct, idempotent DB write via
`DatabaseInAppProvider` — no external network call, so failures here are
genuinely rare and always transient). Gate 5 adds PUSH (APNs/FCM/WebPush,
selected per-device off `device_token.platform` — real network calls, so
transient/permanent/not-configured failures are all in play the same way
EMAIL's are). SMS is not polled yet — no rule targets it (plan §17 item
9).

Unified Notifications Phase 0: rows are claimed one at a time with
`FOR UPDATE SKIP LOCKED` and each is dispatched in its own transaction, so
running more than one replica is safe and no row's failure can roll back or
block another (see `DeliveryDispatchService`'s docstring for the remaining
at-least-once window). Unexpected per-row exceptions quarantine that row;
unexpected per-channel or per-tick exceptions are logged and the loop goes on.
"""

import asyncio
import contextlib

from app.api.deps import get_delivery_dispatch_service
from app.core.account_restriction import restriction_gate
from app.core.config import get_settings
from app.db.session import database
from app.models.enums import Channel
from app.services.delivery_dispatch_service import DeliveryDispatchService
from app.services.notification_realtime import get_realtime_publisher
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep

logger = get_logger("notification-service.notification_dispatch_worker")

# Every channel with a real provider wired into `DeliveryDispatchService`.
# Extend this tuple, not the dispatch logic itself, when a new channel's
# provider lands.
_DISPATCHABLE_CHANNELS = (Channel.EMAIL, Channel.IN_APP, Channel.PUSH)


async def _announce_created(service: DeliveryDispatchService) -> None:
    """R2: tells the recipients' open sockets about the in-app rows the transaction just committed. Best effort and
    never raises (the publisher logs and pauses on Redis trouble); with `NOTIFICATIONS_REALTIME_ENABLED` off it does
    nothing at all."""
    publisher = get_realtime_publisher()
    for user_id, notification_id in service.take_created_in_app():
        try:
            await publisher.notification_created(user_id=user_id, notification_id=notification_id)
        except Exception as exc:  # noqa: BLE001 - defence in depth; the row is committed and polling will show it
            logger.warning("notification_dispatch_worker.announce_failed", extra={"error_type": type(exc).__name__})


async def _dispatch_channel(channel: Channel, *, batch_size: int, restricted: set[str] | None) -> int:
    """Up to `batch_size` rows of one channel, ONE transaction per row.
    Returns how many rows were handled (sent, retried, failed or quarantined)."""
    handled = 0
    seen: set = set()  # rows handled this tick; a row left PENDING is not claimed again until the next tick
    while handled < batch_size and not shutdown_requested():
        claimed_id = None
        try:
            async with database.session_scope() as session:
                service = get_delivery_dispatch_service(session)
                delivery = await service.claim_next(channel=channel, restricted_user_ids=restricted, exclude_ids=seen)
                if delivery is None:
                    return handled
                claimed_id = delivery.id
                seen.add(claimed_id)
                await service.dispatch_claimed(delivery)
            # The session has committed (leaving `session_scope` without an error): announce what it wrote.
            await _announce_created(service)
        except Exception as exc:  # noqa: BLE001 - isolate one row; it is quarantined below
            if claimed_id is None:
                # Claiming itself failed (database trouble): stop this channel for this tick.
                logger.error(
                    "notification_dispatch_worker.claim_failed",
                    extra={"channel": channel.value, "error_type": type(exc).__name__},
                )
                return handled
            logger.error(
                "notification_dispatch_worker.row_failed",
                extra={"delivery_id": str(claimed_id), "channel": channel.value, "error_type": type(exc).__name__},
            )
            try:
                async with database.session_scope() as session:
                    quarantined = await get_delivery_dispatch_service(session).quarantine(
                        delivery_id=claimed_id, error_type=type(exc).__name__
                    )
                logger.warning(
                    "notification_dispatch_worker.row_quarantined",
                    extra={"delivery_id": str(claimed_id), "quarantined": quarantined},
                )
            except Exception as quarantine_exc:  # noqa: BLE001 - leave it PENDING; stop this channel for this tick
                logger.error(
                    "notification_dispatch_worker.quarantine_failed",
                    extra={"delivery_id": str(claimed_id), "error_type": type(quarantine_exc).__name__},
                )
                return handled
        handled += 1
    return handled


async def _dispatch_tick(*, batch_size: int) -> int:
    """Unified Notifications Phase 0: each channel and each row are isolated.
    A failure in one channel never stops the others."""
    restricted = await restriction_gate.restricted_set()
    if restricted is None:
        logger.warning("delivery_dispatch_service.user_deliveries_deferred_restriction_unknown")
    dispatched_total = 0
    for channel in _DISPATCHABLE_CHANNELS:
        try:
            dispatched_total += await _dispatch_channel(channel, batch_size=batch_size, restricted=restricted)
        except Exception as exc:  # noqa: BLE001 - defence in depth: one channel never blocks the next
            logger.error(
                "notification_dispatch_worker.channel_failed",
                extra={"channel": channel.value, "error_type": type(exc).__name__},
            )
    return dispatched_total


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_dispatch_worker", settings.log_level, protect_credentials=True)

    logger.info(
        "notification_dispatch_worker.started",
        extra={
            "interval_seconds": settings.notification_dispatch_poll_interval_seconds,
            "batch_size": settings.notification_dispatch_batch_size,
            "push_enabled": settings.push_delivery_enabled,
        },
    )
    if settings.push_requested_without_session_check:
        # M-A Phase 1: see `Settings.push_delivery_enabled`.
        logger.error(
            "push_switch_misconfigured",
            extra={"reason": "NOTIFICATIONS_PUSH_ENABLED is on but DEVICE_REGISTRATION_SESSION_CHECK_ENABLED is off; push stays off"},
        )
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        while not shutdown_requested():
            try:
                dispatched = await _dispatch_tick(batch_size=settings.notification_dispatch_batch_size)
            except Exception as exc:  # noqa: BLE001 - a failed tick (e.g. restriction lookup) must not kill the worker
                logger.error("notification_dispatch_worker.tick_failed", extra={"error_type": type(exc).__name__})
                dispatched = 0
            if dispatched:
                logger.info("notification_dispatch_worker.tick", extra={"dispatched": dispatched})
            await shutdown_sleep(settings.notification_dispatch_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
