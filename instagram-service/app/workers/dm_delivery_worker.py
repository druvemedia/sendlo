"""Polls `instagram.message_deliveries` for rows due an attempt and runs
them through `DeliveryManager` (eligibility -> rate limit -> Meta send ->
record outcome). Mirrors webhook-service's outbox worker on purpose — same
proven poll/backoff shape, one level further down the pipeline.

Runs as its own process (see `__main__` below / the `dm-delivery-worker`
service in docker-compose), separate from both the API process and the
`automation_matched_consumer` — a slow Meta API or a rate-limit backoff here
must never affect intake of new matched events, and vice versa.
"""

import asyncio
import contextlib

from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.rate_limiter import MetaRateLimiter
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("instagram-service.dm_delivery_worker")


def _make_delivery_manager(session, settings: Settings) -> DeliveryManager:
    return DeliveryManager(
        settings=settings,
        delivery_repo=MessageDeliveryRepository(session),
        account_repo=InstagramAccountRepository(session),
        eligibility_checker=EligibilityChecker(messaging_window_hours=settings.messaging_window_hours),
        rate_limiter=MetaRateLimiter(redis_client, settings=settings),
        graph_client=graph_client,
        event_publisher=event_publisher,
        redis_client=redis_client,
    )


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of due PENDING deliveries. Returns how many were attempted.

    Split out from `run_forever` so tests can drive exactly one pass
    deterministically — same reasoning as the outbox worker's `run_once`.
    """
    settings = settings or get_settings()

    async with database.session_scope() as session:
        delivery_repo = MessageDeliveryRepository(session)
        manager = _make_delivery_manager(session, settings)
        due_deliveries = await delivery_repo.list_due(limit=settings.delivery_batch_size)

        for delivery in until_shutdown(due_deliveries):
            try:
                await manager.attempt_delivery(delivery)
            finally:
                # One commit per DM, also when a shutdown cuts the last one off: a DM Meta accepted must not be rolled
                # back to PENDING together with it, or it would be sent again after the restart.
                await session.commit()

        return len(due_deliveries)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.dm-delivery-worker", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "dm_delivery_worker.started", extra={"poll_interval": settings.delivery_poll_interval_seconds}
    )

    try:
        while not shutdown_requested():
            processed = await run_once(settings=settings)
            if processed == 0:
                await shutdown_sleep(settings.delivery_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await graph_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
