"""Consumes `InstagramMessageReceivedEvent` and `InstagramPostbackReceivedEvent`
from RabbitMQ and resumes any `WorkflowExecution` waiting on one from that
sender — the other half of `StepType.WAIT_FOR_MESSAGE` (the pausing half
lives in `WorkflowEngine`, see that module).

Both event types are adapted into a common `InteractionSignal` (see
`app/services/interaction_signal.py`) before the correlate-and-resume logic
runs — that logic doesn't care whether the interaction was a typed message
or a button tap, only whether the resulting `interaction_type` is one this
step's `interaction_types` config accepts.

Deliberately does nothing beyond correlate-and-resume: if no WAITING
execution matches `(instagram_account_id, sender_id)`, the interaction is
simply not for any paused workflow (a normal, unremarkable case — most
inbound DMs/taps won't be replies to a WAIT_FOR_MESSAGE step) and is
dropped, not erred on. Likewise, an interaction type this step's config
doesn't accept (e.g. a typed reply arrives but the step only accepts
`POSTBACK`) is logged and left WAITING, not resumed.

Runs as its own process (see `__main__` below / the
`workflow-interaction-consumer` service in docker-compose).
"""

import asyncio
import contextlib
import uuid

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.interaction_signal import (
    InteractionSignal,
    from_message_event,
    from_postback_event,
)
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.event_bus import (
    BaseEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
)
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import dead_letter_queue_arguments, declare_dead_letter_queue

logger = get_logger("instagram-service.workflow_interaction_consumer")

DEAD_LETTER_ROUTING_KEY = "instagram_message.received.dead"
DEFAULT_ACCEPTED_INTERACTION_TYPES = ["MESSAGE"]


async def _handle_interaction(signal: InteractionSignal) -> None:
    async with database.session_scope() as session:
        executions = WorkflowExecutionRepository(session)

        execution = await executions.get_waiting_execution(
            instagram_account_id=uuid.UUID(signal.instagram_account_id),
            sender_id=signal.sender_id,
        )
        if execution is None:
            logger.info(
                "workflow_interaction.no_waiting_execution",
                extra={"interaction_id": signal.interaction_id, "sender_id": signal.sender_id},
            )
            return

        step = await executions.get_waiting_step(execution.id)
        if step is None:
            # Defensive: the execution row says WAITING but no step does —
            # should be structurally impossible (both are set together by
            # WorkflowEngine._start_waiting), not something normal traffic
            # can reach.
            logger.warning(
                "workflow_interaction.waiting_execution_missing_step",
                extra={"interaction_id": signal.interaction_id, "workflow_execution_id": str(execution.id)},
            )
            return

        accepted_types = step.config.get("interaction_types", DEFAULT_ACCEPTED_INTERACTION_TYPES)
        if signal.interaction_type.value not in accepted_types:
            logger.info(
                "workflow_interaction.ignored_unaccepted_type",
                extra={
                    "interaction_id": signal.interaction_id,
                    "workflow_execution_id": str(execution.id),
                    "interaction_type": signal.interaction_type.value,
                    "accepted_types": accepted_types,
                },
            )
            return

        resolved_by = {
            "interaction_type": signal.interaction_type.value,
            "payload": signal.payload,
            "title": signal.title,
        }

        engine = WorkflowEngine(execution_repo=executions, registry={}, event_publisher=event_publisher)
        await engine.resume_from_message(execution, step, resolved_by=resolved_by)
        logger.info(
            "workflow_interaction.resumed",
            extra={
                "interaction_id": signal.interaction_id,
                "workflow_execution_id": str(execution.id),
                "interaction_type": signal.interaction_type.value,
            },
        )


async def handle_instagram_message_received(event: BaseEvent) -> None:
    assert isinstance(event, InstagramMessageReceivedEvent)
    await _handle_interaction(from_message_event(event))


async def handle_instagram_postback_received(event: BaseEvent) -> None:
    assert isinstance(event, InstagramPostbackReceivedEvent)
    await _handle_interaction(from_postback_event(event))


async def _dispatch(event: BaseEvent) -> None:
    """Bound to both routing keys on one queue — `EventConsumer` has
    already resolved `event` to its concrete class via `EVENT_REGISTRY`
    before calling this, so dispatch is a plain isinstance check.
    """
    if isinstance(event, InstagramMessageReceivedEvent):
        await handle_instagram_message_received(event)
    elif isinstance(event, InstagramPostbackReceivedEvent):
        await handle_instagram_postback_received(event)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.workflow-interaction-consumer", settings.log_level)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client,
        queue_name=settings.workflow_interaction_queue,
        routing_key=DEAD_LETTER_ROUTING_KEY,
    )

    logger.info("workflow_interaction_consumer.started", extra={"queue": settings.workflow_interaction_queue})
    heartbeat_task = asyncio.create_task(run_heartbeat())
    try:
        await event_consumer.consume(
            queue_name=settings.workflow_interaction_queue,
            routing_keys=["instagram_message.received", "instagram_postback.received"],
            handler=_dispatch,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
        )
        await asyncio.Event().wait()
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
