"""Consumes `CommentReceivedEvent` from RabbitMQ and runs it through the
Automation Engine (Milestone 7): match -> cooldown/trigger checks -> render
-> execute (publish `AutomationMatchedEvent`, or just log for a dry run).

Runs as its own process (see `__main__` below / the `comment-consumer`
service in docker-compose), separate from the API process. Milestone 8
replaces the "execute" step's meaning (currently: publish an event) with
nothing new here — it adds a *new* consumer of `AutomationMatchedEvent` that
actually calls Meta; this file doesn't change.
"""

import asyncio
import contextlib

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.automation_repository import AutomationRepository
from app.services.action_executor import ActionExecutor
from app.services.automation_service import AutomationService
from app.services.cooldown_manager import CooldownManager
from app.services.exceptions import AutomationDisabled, CooldownActive, TriggerLimitExceeded
from app.services.matcher import AutomationMatcher
from app.services.trigger_counter import TriggerCounter
from sendlo_shared.event_bus import BaseEvent, CommentReceivedEvent
from sendlo_shared.exceptions import UsageLimitExceededException
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.templates import TemplateRenderer
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("automation-service.comment_consumer")

DEAD_LETTER_ROUTING_KEY = "comment.received.dead"


async def handle_comment_received(event: BaseEvent) -> None:
    assert isinstance(event, CommentReceivedEvent)

    async with database.session_scope() as session:
        repo = AutomationRepository(session)
        service = AutomationService(
            automation_repo=repo,
            matcher=AutomationMatcher(repo),
            template_renderer=TemplateRenderer(),
            cooldown_manager=CooldownManager(redis_client),
            trigger_counter=TriggerCounter(redis_client),
            action_executor=ActionExecutor(event_publisher),
            redis_client=redis_client,
        )

        try:
            await service.process_comment_event(event)
        except (CooldownActive, TriggerLimitExceeded, AutomationDisabled, UsageLimitExceededException) as exc:
            # Normal, expected outcomes of matching — not processing
            # failures. Must NOT propagate: re-raising here would nack the
            # message and (with no requeue) dead-letter a perfectly healthy
            # "we chose not to send a DM" decision. A plan-limit rejection
            # (Usage & Limits Tracking, Phase 7) is architecturally the
            # same kind of outcome as the other three.
            logger.info(
                "automation.match_suppressed",
                extra={
                    "event_id": event.event_id,
                    "comment_id": event.comment_id,
                    "reason": type(exc).__name__,
                },
            )


async def _log_comment_events_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.comment_events_queue)
    queue = f"{settings.comment_events_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.comment-consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.comment_events_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("comment_consumer.started", extra={"queue": settings.comment_events_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_comment_events_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.comment_events_queue,
            routing_keys=["comment.received"],
            handler=handle_comment_received,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
            # A match reserves plan quota and publishes `automation.matched`, which leads to a DM. Handling a cut-off
            # one again could do both twice, so it goes to the dead-letter queue.
            requeue_interrupted=False,
        )
        # `consume()` registers the callback and returns immediately (aio-pika
        # delivers messages via the connection's own I/O loop) — keep the
        # process alive for as long as the connection is.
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
