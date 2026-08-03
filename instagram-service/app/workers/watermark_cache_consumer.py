"""Consumes `EntitlementChangedEvent` (payment-service) and materializes
its `watermark` field into Redis, which `DeliveryManager._apply_watermark`
reads on every DM send — no synchronous call to payment-service on that,
the highest-frequency send path in the product.

Same idempotent-overwrite reasoning as automation-service's
`capability_cache_consumer`: `EntitlementChangedEvent` is a current-state
snapshot, not a delta, so a duplicate delivery or a replay is a safe
overwrite. Mirrors that worker's exact shape — its own process (see
`__main__` below / the `watermark-cache-consumer` service in
docker-compose), separate from the API process and every other worker.
"""

import asyncio
import contextlib

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from sendlo_shared.cache import WatermarkCacheEntry, watermark_cache_key
from sendlo_shared.event_bus import BaseEvent, EntitlementChangedEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

logger = get_logger("instagram-service.watermark_cache_consumer")

DEAD_LETTER_ROUTING_KEY = "entitlement.changed.dead"


async def handle_entitlement_changed(event: BaseEvent) -> None:
    assert isinstance(event, EntitlementChangedEvent)
    await redis_client.set_json(
        watermark_cache_key(event.user_id),
        WatermarkCacheEntry(subscription_active=event.subscription_active, watermark=event.watermark).model_dump(),
    )
    logger.info("watermark_cache.updated", extra={"user_id": event.user_id})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.watermark-cache-consumer", settings.log_level)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.watermark_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("watermark_cache_consumer.started", extra={"queue": settings.watermark_events_queue})
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        await event_consumer.consume(
            queue_name=settings.watermark_events_queue,
            routing_keys=["entitlement.changed"],
            handler=handle_entitlement_changed,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await asyncio.Event().wait()
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()


if __name__ == "__main__":
    asyncio.run(run_forever())
