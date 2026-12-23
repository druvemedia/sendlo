"""Consumes `WorkflowPublishedEvent` from RabbitMQ and materializes it into
this service's own durable `workflow_versions` replica — nothing else.
Milestone 3, Phase 3B: no execution, no workflow engine, no retries beyond
the event framework's own redelivery (see `EventConsumer`).

Insert-only by design: a published workflow version is immutable, so this
consumer never updates an existing `workflow_versions` row.
`WorkflowVersionRepository.create_if_not_duplicate` reports `None` for any
`workflow_id` already on file — this handler then compares the *stored*
hash against the *incoming* one:

  - identical hash  -> an ordinary duplicate delivery (RabbitMQ redelivery,
    or a legitimate replay). Logged and acked, nothing written.
  - different hash   -> the same identity claiming different content. That
    should be structurally impossible (automation-service mints a new
    `workflow_id` per version, never reuses one) — logged as an error for
    investigation, but still acked: the stored row is left untouched
    either way, and endlessly redelivering a message that will never
    resolve itself serves no purpose.

No "latest wins" logic lives here on purpose: out-of-order delivery (v2
arriving before v1) is completely fine — each version is independently
inserted under its own `workflow_id`, deciding what's "current" is
`Automation.workflow_id`/`workflow_version` on the automation-service side,
never something this replica computes for itself.

Runs as its own process (see `__main__` below / the
`workflow-definition-consumer` service in docker-compose).
"""

import asyncio
import contextlib
import uuid

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.workflow_version_repository import WorkflowVersionRepository
from sendlo_shared.event_bus import BaseEvent, WorkflowPublishedEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("instagram-service.workflow_definition_consumer")

DEAD_LETTER_ROUTING_KEY = "workflow.published.dead"


async def handle_workflow_published(event: BaseEvent) -> None:
    assert isinstance(event, WorkflowPublishedEvent)

    workflow_id = uuid.UUID(event.workflow_id)
    steps = [step.model_dump() for step in event.steps]

    async with database.session_scope() as session:
        repo = WorkflowVersionRepository(session)
        replica = await repo.create_if_not_duplicate(
            workflow_id=workflow_id,
            automation_id=uuid.UUID(event.automation_id),
            version=event.version,
            steps=steps,
            content_hash=event.content_hash,
            published_at=event.occurred_at,
        )
        if replica is not None:
            logger.info(
                "workflow_definition.replicated",
                extra={
                    "event_id": event.event_id,
                    "workflow_id": event.workflow_id,
                    "automation_id": event.automation_id,
                    "version": event.version,
                },
            )
            return

        existing = await repo.get_by_workflow_id(workflow_id)
        if existing is not None and existing.content_hash != event.content_hash:
            logger.error(
                "workflow_definition.hash_mismatch_on_replay",
                extra={
                    "event_id": event.event_id,
                    "workflow_id": event.workflow_id,
                    "stored_hash": existing.content_hash,
                    "incoming_hash": event.content_hash,
                },
            )
        else:
            logger.info(
                "workflow_definition.duplicate_skipped",
                extra={"event_id": event.event_id, "workflow_id": event.workflow_id},
            )


async def _log_workflow_published_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.workflow_published_queue)
    queue = f"{settings.workflow_published_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.workflow-definition-consumer", settings.log_level, protect_credentials=True
    )

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client,
        queue_name=settings.workflow_published_queue,
        routing_key=DEAD_LETTER_ROUTING_KEY,
    )

    logger.info("workflow_definition_consumer.started", extra={"queue": settings.workflow_published_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_workflow_published_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.workflow_published_queue,
            routing_keys=["workflow.published"],
            handler=handle_workflow_published,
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
