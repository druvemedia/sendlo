"""Consumes `EntitlementChangedEvent` (payment-service) and materializes it
into Redis under two separate cache keys — `watermark:{user_id}` (read by
`DeliveryManager._apply_watermark` on every DM send) and, since Usage &
Limits Tracking Phase 2, `entitlement:{user_id}` (read by the resource-count
checks and usage gate added in later phases). Both facets come off the same
event, so one worker/queue/subscription handles both — a second consumer
bound to the identical routing key would just double RabbitMQ delivery for
no benefit. The file/queue name stays `watermark_cache_consumer` (renaming
would touch `WATERMARK_EVENTS_QUEUE`/docker-compose for no functional
gain); its actual scope is "instagram-service's view of current
entitlement," of which watermark was simply the first field consumed.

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
from sendlo_shared.cache import (
    EntitlementCacheEntry,
    WatermarkCacheEntry,
    entitlement_cache_key,
    free_plan_cache_key,
    watermark_cache_key,
)
from sendlo_shared.event_bus import BaseEvent, EntitlementChangedEvent, FreePlanChangedEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("instagram-service.watermark_cache_consumer")

DEAD_LETTER_ROUTING_KEY = "entitlement.changed.dead"


async def handle_entitlement_changed(event: BaseEvent) -> None:
    assert isinstance(event, EntitlementChangedEvent)
    await redis_client.set_json(
        watermark_cache_key(event.user_id),
        WatermarkCacheEntry(subscription_active=event.subscription_active, watermark=event.watermark).model_dump(),
    )
    await redis_client.set_json(
        entitlement_cache_key(event.user_id),
        EntitlementCacheEntry(
            subscription_active=event.subscription_active,
            plan_id=event.plan_id,
            limits=event.limits,
            features=event.features,
            period_start=event.period_start,
            period_end=event.period_end,
        ).model_dump(mode="json"),
    )
    logger.info("watermark_cache.updated", extra={"user_id": event.user_id})


async def handle_free_plan_changed(event: BaseEvent) -> None:
    """Super Admin Control Plane project (Free Plan §6e) — same shared,
    not-per-user `entitlement:free_plan` key `automation-service`'s
    `capability_cache_consumer` writes; instagram-service's resource-count/
    entitlement checks (`workflow_engine.py`'s follow-gate check,
    `oauth_service.py`'s accounts limit) read it via the same
    `get_effective_limits`/`get_effective_features` three-tier fallback,
    unchanged here. Deliberately does NOT touch `watermark:{user_id}` —
    that key stays purely per-user; Free-tier watermark behavior is
    unchanged by this project (still instagram-service's own local
    `free_tier_default`, per `get_watermark_config`)."""
    assert isinstance(event, FreePlanChangedEvent)
    await redis_client.set_json(
        free_plan_cache_key(),
        EntitlementCacheEntry(
            subscription_active=False,
            plan_id=event.plan_id,
            limits=event.limits,
            features=event.features,
            period_start=None,
            period_end=None,
        ).model_dump(mode="json"),
    )
    logger.info("free_plan_cache.updated", extra={"plan_id": event.plan_id})


async def _dispatch(event: BaseEvent) -> None:
    if isinstance(event, EntitlementChangedEvent):
        await handle_entitlement_changed(event)
    elif isinstance(event, FreePlanChangedEvent):
        await handle_free_plan_changed(event)


async def _log_watermark_events_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.watermark_events_queue)
    queue = f"{settings.watermark_events_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.watermark-cache-consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.watermark_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("watermark_cache_consumer.started", extra={"queue": settings.watermark_events_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_watermark_events_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.watermark_events_queue,
            routing_keys=["entitlement.changed", "plan.free_changed"],
            handler=_dispatch,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await serve_until_shutdown(rabbitmq_client)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()


if __name__ == "__main__":
    run_worker(run_forever)
