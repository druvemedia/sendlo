"""Consumes `CapabilityChangedEvent` (auth-service),
`InstagramStatusChangedEvent` (instagram-service), and — since Usage &
Limits Tracking Phase 2 — `EntitlementChangedEvent` (payment-service), and
materializes each into Redis. The first two feed `CapabilityService`'s
dependency (wired in `app/api/deps.py`); `EntitlementChangedEvent` feeds the
`entitlement:{user_id}` cache the resource-count checks (Phase 5) and usage
gate (Phase 7, for `automation_runs`) read directly — no synchronous call
to payment-service from automation-service's hot paths. Reusing this
existing queue/worker for the third event type (rather than standing up a
dedicated one) follows the exact reasoning instagram-service's
`watermark_cache_consumer` already applies to its own second cache key.

All three events represent *current state*, not deltas — a duplicate
delivery or a manual replay (`rebuild_capability_cache`/
`rebuild_instagram_status`, Milestone 10's operational recovery tools) is a
safe, idempotent overwrite, not a correctness risk. This is what lets a
full Redis data loss be repaired by simply re-running those scripts, with
no HTTP call between services and no service reaching into another's
database.

Runs as its own process (see `__main__` below / the
`capability-cache-consumer` service in docker-compose), separate from the
API process and the comment consumer — mirrors
`app/workers/comment_consumer.py`'s exact shape.
"""

import asyncio
import contextlib

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from sendlo_shared.cache import (
    CapabilityCacheEntry,
    EntitlementCacheEntry,
    InstagramStatusCacheEntry,
    capability_cache_key,
    entitlement_cache_key,
    free_plan_cache_key,
    instagram_status_cache_key,
)
from sendlo_shared.event_bus import (
    BaseEvent,
    CapabilityChangedEvent,
    EntitlementChangedEvent,
    FreePlanChangedEvent,
    InstagramStatusChangedEvent,
)
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("automation-service.capability_cache_consumer")

DEAD_LETTER_ROUTING_KEY = "capability.changed.dead"


async def handle_capability_changed(event: BaseEvent) -> None:
    assert isinstance(event, CapabilityChangedEvent)
    await redis_client.set_json(
        capability_cache_key(event.user_id),
        CapabilityCacheEntry(
            email_verified=event.email_verified,
            phone_verified=event.phone_verified,
            has_credential=event.has_credential,
        ).model_dump(),
    )
    logger.info("capability_cache.updated", extra={"user_id": event.user_id})


async def handle_instagram_status_changed(event: BaseEvent) -> None:
    assert isinstance(event, InstagramStatusChangedEvent)
    await redis_client.set_json(
        instagram_status_cache_key(event.user_id),
        InstagramStatusCacheEntry(connected=event.connected, token_expired=event.token_expired).model_dump(),
    )
    logger.info("instagram_status_cache.updated", extra={"user_id": event.user_id})


async def handle_entitlement_changed(event: BaseEvent) -> None:
    assert isinstance(event, EntitlementChangedEvent)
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
    logger.info("entitlement_cache.updated", extra={"user_id": event.user_id})


async def handle_free_plan_changed(event: BaseEvent) -> None:
    """Super Admin Control Plane project (Free Plan §6e) — writes the
    single, well-known (not per-user) `entitlement:free_plan` key so every
    free-tier user with no per-user cache entry (the overwhelming
    majority — "Population A") sees the new Free plan values on their very
    next request, with zero per-user event/write. Same
    `EntitlementCacheEntry` shape as `handle_entitlement_changed`,
    `subscription_active=False`, no `user_id` (this key isn't scoped to
    one)."""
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
    if isinstance(event, CapabilityChangedEvent):
        await handle_capability_changed(event)
    elif isinstance(event, InstagramStatusChangedEvent):
        await handle_instagram_status_changed(event)
    elif isinstance(event, EntitlementChangedEvent):
        await handle_entitlement_changed(event)
    elif isinstance(event, FreePlanChangedEvent):
        await handle_free_plan_changed(event)


async def _log_capability_events_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.capability_events_queue)
    queue = f"{settings.capability_events_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.capability-cache-consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.capability_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("capability_cache_consumer.started", extra={"queue": settings.capability_events_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_capability_events_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.capability_events_queue,
            routing_keys=[
                "capability.changed",
                "instagram_status.changed",
                "entitlement.changed",
                "plan.free_changed",
            ],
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
