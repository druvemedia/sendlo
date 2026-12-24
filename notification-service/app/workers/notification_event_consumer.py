"""Binds `notification_events` to `sendlo.events` on the fixed routing-key
allowlist from plan §7 — zero changes to any publisher, per the proven
fan-out precedent (`automation.matched` already has three independent
consumer queues on the same exchange/routing key with no coordination;
proven again live for this exact queue in Gate 1 with a real
`WorkflowStepFailedEvent`).

Gate 2: the handler now does real work — `RulesEngineService.handle_event`
matches the event against `notification_rules` and creates `PENDING`/
`SUPPRESSED` `notification_deliveries` rows. Gate 1's version only logged
receipt.
"""

import asyncio
import contextlib
import uuid

from app.api.deps import get_rules_engine_service
from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.db.session import database
from app.repositories.device_token_repository import DeviceTokenRepository
from app.services.device_token_service import DeviceTokenService
from sendlo_shared.event_bus import AuthSecurityEvent, BaseEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("notification-service.notification_event_consumer")

DEAD_LETTER_ROUTING_KEY = "notification_events.dead"

# Plan §7's fixed allowlist — every event a notification rule could
# plausibly trigger on. Static at startup (RabbitMQ topic bindings aren't
# dynamically re-bound per `notification_rules` row) — a rule's own
# `enabled` flag is the actual per-rule on/off switch, checked after the
# event is received (inside `RulesEngineService`), not at the binding
# level.
ROUTING_KEYS = [
    "user.registered",
    "auth.security_event",
    "instagram_account.connected",
    "instagram_status.changed",
    "workflow_step.failed",
    "workflow.completed",
    "payment.succeeded",
    "payment.failed",
    "payment.refunded",
    "payment.dispute_created",
    "subscription.created",
    "subscription.activated",
    "subscription.renewed",
    "subscription.cancelled",
    "subscription.expired",
    "subscription.past_due",
    "trial.started",
    "trial.ended",
    # Unified Notifications Phase 1 (gmb-service). High-volume events (comments, DMs, automation matches) are
    # deliberately never bound: see `app/services/event_notifications.NEVER_BOUND_HIGH_VOLUME_EVENTS`.
    "gmb.review.discovered",
    "gmb.status.changed",
    "gmb.reply.published",
    "gmb.post.published",
    "gmb.post.failed",
    # Phase 1B (review-service, via its outbox): the two review outcomes the business owner acts on. The other
    # review.* events (funnel steps, AI generation, copy/redirect beacons, config-time) are deliberately not bound.
    "review.private_feedback_submitted",
    "review.review_collected",
]


# Unified Notifications Phase 0: auth-service actions after which other signed-in devices are
# signed out. Every push registration of the user is invalidated; a device that is still signed
# in registers again on its next launch/foreground (docs/frontend-handbook/15-mobile-integration.md
# §15.9). Plain logout publishes no event: the client unregisters its own device before logging out.
SESSION_ENDING_SECURITY_ACTIONS = frozenset({"SESSIONS_REVOKED", "PHONE_CHANGED"})


async def handle_event(event: BaseEvent) -> None:
    async with database.session_scope() as session:
        if isinstance(event, AuthSecurityEvent) and event.action in SESSION_ENDING_SECURITY_ACTIONS:
            await DeviceTokenService(device_token_repo=DeviceTokenRepository(session)).invalidate_all_for_user(
                uuid.UUID(event.user_id)
            )
        rules_engine = get_rules_engine_service(session)
        await rules_engine.handle_event(event)


async def _log_notification_events_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.notification_events_queue)
    queue = f"{settings.notification_events_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_event_consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.notification_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("notification_event_consumer.started", extra={"queue": settings.notification_events_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_notification_events_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.notification_events_queue,
            routing_keys=ROUTING_KEYS,
            handler=handle_event,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await serve_until_shutdown(rabbitmq_client)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
