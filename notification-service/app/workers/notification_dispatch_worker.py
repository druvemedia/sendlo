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
"""

import asyncio
import contextlib

from app.api.deps import get_delivery_dispatch_service
from app.core.config import get_settings
from app.db.session import database
from app.models.enums import Channel
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("notification-service.notification_dispatch_worker")

# Every channel with a real provider wired into `DeliveryDispatchService`.
# Extend this tuple, not the dispatch logic itself, when a new channel's
# provider lands.
_DISPATCHABLE_CHANNELS = (Channel.EMAIL, Channel.IN_APP, Channel.PUSH)


async def _dispatch_tick(*, batch_size: int) -> int:
    dispatched_total = 0
    async with database.session_scope() as session:
        dispatch_service = get_delivery_dispatch_service(session)
        for channel in _DISPATCHABLE_CHANNELS:
            dispatched_total += await dispatch_service.dispatch_batch(channel=channel, limit=batch_size)
    return dispatched_total


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_dispatch_worker", settings.log_level)

    logger.info(
        "notification_dispatch_worker.started",
        extra={
            "interval_seconds": settings.notification_dispatch_poll_interval_seconds,
            "batch_size": settings.notification_dispatch_batch_size,
        },
    )
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        while True:
            dispatched = await _dispatch_tick(batch_size=settings.notification_dispatch_batch_size)
            if dispatched:
                logger.info("notification_dispatch_worker.tick", extra={"dispatched": dispatched})
            await asyncio.sleep(settings.notification_dispatch_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
