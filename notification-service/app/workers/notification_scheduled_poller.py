"""DB-polling worker for the `SCHEDULED_CHECK`-type `notification_rules`
rows — the three confirmed-missing "-soon" warnings (subscription
expiring, Instagram token expiring, usage threshold reached) that have no
real domain event to consume, per plan §1.2/§7. Same DB-polling shape as
`subscription_worker`/`workflow_worker` — no RabbitMQ consumption here.

**Gate 1 (scaffold) — no real check handlers yet.** Those are added in
Gate 6 (plan §15 step 6), once it's confirmed whether payment-service/
usage-service/instagram-service's existing internal read APIs already
expose the needed fields or need a small addition each. This stub proves
the worker process starts, heartbeats, and sleeps on the configured
interval.
"""

import asyncio
import contextlib

from app.core.config import get_settings
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("notification-service.notification_scheduled_poller")


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_scheduled_poller", settings.log_level)

    logger.info(
        "notification_scheduled_poller.started",
        extra={"interval_seconds": settings.notification_scheduled_poll_interval_seconds},
    )
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        while True:
            logger.info("notification_scheduled_poller.tick")
            await asyncio.sleep(settings.notification_scheduled_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task


if __name__ == "__main__":
    asyncio.run(run_forever())
