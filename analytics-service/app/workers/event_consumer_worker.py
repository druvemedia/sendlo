"""Ingests every event in `SUBSCRIBED_EVENT_NAMES` (see
`app/services/event_mapper.py`) into `raw_events`, one durable queue bound
to all of them on the shared `sendlo.events` exchange.

Idempotency is two-layered, same as every other consumer in this codebase:
`EventConsumer`'s Redis-backed pre-check (fast path, `event_processed:*`)
plus `RawEventRepository.record`'s `event_id` unique-constraint insert (the
durable guarantee — correct even if the Redis key was never set or already
expired). A handler failure here must never corrupt `raw_events`: `record`
either inserts a complete row or raises before touching the table at all,
there is no partial-write state to leave behind.

Runs as its own process (see `__main__` below / the
`analytics-event-consumer` service in docker-compose), separate from the
aggregation worker and the API — a slow ingestion burst must never delay
already-computed dashboards, and a slow aggregation pass must never back
up event ingestion.
"""

import asyncio
import contextlib

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.raw_event_repository import RawEventRepository
from app.services.event_mapper import SUBSCRIBED_EVENT_NAMES, map_event
from sendlo_shared.event_bus import BaseEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("analytics-service.event_consumer_worker")

DEAD_LETTER_ROUTING_KEY = "analytics.raw_events.dead"


async def handle_event(event: BaseEvent) -> None:
    dimensions = map_event(event)
    async with database.session_scope() as session:
        inserted = await RawEventRepository(session).record(event, dimensions)
    logger.info(
        "raw_event.ingested" if inserted else "raw_event.duplicate_skipped",
        extra={"event_id": event.event_id, "event_name": event.event_name},
    )


async def _log_event_consumer_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.event_consumer_queue)
    queue = f"{settings.event_consumer_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.event-consumer-worker", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.event_consumer_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info(
        "event_consumer_worker.started",
        extra={"queue": settings.event_consumer_queue, "routing_keys": len(SUBSCRIBED_EVENT_NAMES)},
    )
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_event_consumer_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.event_consumer_queue,
            routing_keys=SUBSCRIBED_EVENT_NAMES,
            handler=handle_event,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await serve_until_shutdown(rabbitmq_client)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
