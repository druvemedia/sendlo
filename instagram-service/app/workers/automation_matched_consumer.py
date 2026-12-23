"""Consumes `AutomationMatchedEvent` from RabbitMQ and durably records the
intent to act on it — nothing more. Deliberately does NOT call Meta or
check rate limits/eligibility here: those are time-sensitive and belong in
`dm_delivery_worker`/`workflow_worker`'s poll loops, which re-check them at
the actual moment of send, not at intake time (see `EligibilityChecker`'s
docstring for why).

This mirrors why webhook-service's ingestion (fast, durable, dumb) is a
separate concern from its outbox worker (does the actual work) — the same
split, one level further down the pipeline.

Milestone 4, Checkpoint 4.1: branches on `event.workflow_id` — present means
this automation has a published workflow, so intake creates a
`WorkflowExecution` + its `WorkflowExecutionStep` snapshot instead of a
`MessageDelivery` row. The legacy path (`workflow_id` absent) is completely
untouched.

Runs as its own process (see `__main__` below / the
`automation-matched-consumer` service in docker-compose).
"""

import asyncio
import contextlib
import uuid

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.repositories.workflow_version_repository import WorkflowVersionRepository
from app.services.exceptions import WorkflowVersionNotReplicated
from sendlo_shared.event_bus import AutomationMatchedEvent, BaseEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("instagram-service.automation_matched_consumer")

DEAD_LETTER_ROUTING_KEY = "automation.matched.dead"


async def handle_automation_matched(event: BaseEvent) -> None:
    assert isinstance(event, AutomationMatchedEvent)

    if event.dry_run:
        # Should never actually arrive on the wire (automation-service
        # doesn't publish dry-run matches) — defensive, not load-bearing.
        logger.info("delivery.skipped_dry_run", extra={"event_id": event.event_id})
        return

    if event.workflow_id is not None:
        await _handle_workflow_path(event)
    else:
        # DEPRECATED (Milestone M2 cutover): reached only by automations
        # `cutover_workflows.py` hasn't repointed yet. Keep this path and its
        # MessageDelivery table intact through the full observation period
        # (Milestone M3) — remove only after parity/stability are confirmed
        # for every automation that has been cut over (Milestone M4).
        await _handle_legacy_path(event)


async def _handle_legacy_path(event: AutomationMatchedEvent) -> None:
    async with database.session_scope() as session:
        repo = MessageDeliveryRepository(session)
        delivery = await repo.create_if_not_duplicate(
            event_id=event.event_id,
            automation_id=uuid.UUID(event.automation_id),
            user_id=uuid.UUID(event.user_id),
            instagram_account_id=uuid.UUID(event.instagram_account_id),
            recipient_id=event.recipient_id,
            comment_id=event.comment_id,
            matched_keyword=event.matched_keyword,
            message=event.message,
            link=event.link,
            comment_created_at=event.comment_created_at,
        )
        if delivery is None:
            logger.info("delivery.duplicate_skipped", extra={"event_id": event.event_id})
        else:
            logger.info(
                "delivery.intake_recorded",
                extra={"event_id": event.event_id, "delivery_id": str(delivery.id)},
            )


async def _handle_workflow_path(event: AutomationMatchedEvent) -> None:
    async with database.session_scope() as session:
        versions = WorkflowVersionRepository(session)
        executions = WorkflowExecutionRepository(session)

        workflow_version = await versions.get_by_workflow_id(uuid.UUID(event.workflow_id))
        if workflow_version is None:
            # Raising nacks the message for redelivery via the existing
            # EventConsumer/DLQ machinery — see WorkflowVersionNotReplicated's
            # docstring for why this is expected to self-heal, not a bug.
            raise WorkflowVersionNotReplicated(
                f"workflow_id={event.workflow_id} not yet replicated (event_id={event.event_id})"
            )

        execution = await executions.create_if_not_duplicate(
            event_id=event.event_id,
            automation_id=uuid.UUID(event.automation_id),
            user_id=uuid.UUID(event.user_id),
            instagram_account_id=uuid.UUID(event.instagram_account_id),
            workflow_id=uuid.UUID(event.workflow_id),
            workflow_version=event.workflow_version,
            recipient_id=event.recipient_id,
            comment_id=event.comment_id,
            comment_created_at=event.comment_created_at,
            matched_keyword=event.matched_keyword,
            commenter_username=event.commenter_username,
            comment_text=event.comment_text,
        )
        if execution is None:
            logger.info("workflow_execution.duplicate_skipped", extra={"event_id": event.event_id})
            return

        # Disabled steps (is_active=False) never enter the execution plan at
        # all — a step's absence is what "off" means, matching WorkflowStep's
        # own is_active semantics (see that model's docstring).
        active_steps = [step for step in workflow_version.steps if step.get("is_active", True)]

        # If this workflow will reach a WAIT_FOR_MESSAGE step, and this exact
        # recipient already has another execution WAITING, skip the whole
        # execution now — before its SEND_DM ever runs. Discovered via a
        # live test: checking this only at the WAIT_FOR_MESSAGE step (see
        # WorkflowEngine._start_waiting, kept as a defense-in-depth
        # backstop) was too late — a repeated trigger from the same
        # recipient (e.g. commenting the keyword five times) had already
        # sent its own "reply to continue" DM before being rejected.
        if any(step.get("step_type") == "WAIT_FOR_MESSAGE" for step in active_steps):
            conflicting = await executions.get_waiting_execution(
                instagram_account_id=execution.instagram_account_id, sender_id=execution.recipient_id
            )
            if conflicting is not None:
                await executions.mark_execution_skipped(execution)
                logger.info(
                    "workflow_execution.skipped_existing_wait",
                    extra={
                        "event_id": event.event_id,
                        "workflow_execution_id": str(execution.id),
                        "conflicting_workflow_execution_id": str(conflicting.id),
                    },
                )
                return

        step_rows = await executions.create_steps(workflow_execution_id=execution.id, steps=active_steps)

        if not step_rows:
            # Every step disabled — nothing to run; complete trivially
            # rather than leaving an execution stuck PENDING forever with
            # no work that could ever advance it.
            await executions.mark_execution_completed(execution)
            logger.info(
                "workflow_execution.completed_with_no_active_steps",
                extra={"event_id": event.event_id, "workflow_execution_id": str(execution.id)},
            )
            return

        logger.info(
            "workflow_execution.intake_recorded",
            extra={
                "event_id": event.event_id,
                "workflow_execution_id": str(execution.id),
                "step_count": len(step_rows),
            },
        )


async def _log_automation_matched_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.automation_matched_queue)
    queue = f"{settings.automation_matched_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.automation-matched-consumer", settings.log_level, protect_credentials=True
    )

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client,
        queue_name=settings.automation_matched_queue,
        routing_key=DEAD_LETTER_ROUTING_KEY,
    )

    logger.info("automation_matched_consumer.started", extra={"queue": settings.automation_matched_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_automation_matched_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.automation_matched_queue,
            routing_keys=["automation.matched"],
            handler=handle_automation_matched,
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
