"""Consumes `InstagramMessageReceivedEvent` and `InstagramPostbackReceivedEvent`
from RabbitMQ and resumes any `WorkflowExecution` waiting on one from that
sender — the other half of `StepType.WAIT_FOR_MESSAGE`/`FOLLOW_GATE` (the
pausing half of both lives in `WorkflowEngine`, see that module).

Both event types are adapted into a common `InteractionSignal` (see
`app/services/interaction_signal.py`) before the correlate-and-resume logic
runs — that logic doesn't care whether the interaction was a typed message
or a button tap, only whether the resulting `interaction_type` is one the
waiting step accepts.

Deliberately does nothing beyond correlate-and-resume: if no WAITING
execution matches `(instagram_account_id, sender_id)`, the interaction is
simply not for any paused workflow (a normal, unremarkable case — most
inbound DMs/taps won't be replies to a paused step) and is dropped, not
erred on. Likewise, an interaction type the waiting step doesn't accept
(e.g. a typed reply arrives but a WAIT_FOR_MESSAGE step only accepts
`POSTBACK`, or ANY typed reply arrives for a `FOLLOW_GATE` step, which only
ever accepts `POSTBACK` — see `_handle_interaction` below) is logged and
left WAITING, not resumed.

`FOLLOW_GATE` steps dispatch to `WorkflowEngine.resume_follow_gate`
instead of `resume_from_message` — unlike a plain WAIT_FOR_MESSAGE resume,
that method does NOT unconditionally complete the step; see its own
docstring for why (the entire "never assume following" security property
this feature depends on lives there, not here — this consumer's only job
is correlating the interaction to the right execution/step and picking
which of the two resume methods applies).

Runs as its own process (see `__main__` below / the
`workflow-interaction-consumer` service in docker-compose).
"""

import asyncio
import contextlib
import uuid

from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_consumer, event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.follow_gate_prompter import FollowGatePrompter
from app.services.follow_gate_rate_limiter import FollowGateRateLimiter
from app.services.follow_verification import MetaFollowVerificationService
from app.services.interaction_signal import (
    InteractionSignal,
    from_message_event,
    from_postback_event,
)
from app.services.meta_call_guard import MetaCallGuard
from app.services.rate_limiter import MetaRateLimiter
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.enums import InteractionType, StepType
from sendlo_shared.event_bus import (
    BaseEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
)
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("instagram-service.workflow_interaction_consumer")

DEAD_LETTER_ROUTING_KEY = "instagram_message.received.dead"
DEFAULT_ACCEPTED_INTERACTION_TYPES = ["MESSAGE"]


def _make_engine(session, settings: Settings) -> WorkflowEngine:
    """Same construction shape as `workflow_worker._make_engine` — this
    consumer never calls `advance()`/dispatches through the executor
    registry (`registry={}`), but `resume_follow_gate` needs the same
    real Meta-call-capable collaborators `_start_follow_gate` does.
    """
    account_repo = InstagramAccountRepository(session)
    rate_limiter = MetaRateLimiter(redis_client, settings=settings)
    delivery_manager = DeliveryManager(
        settings=settings,
        delivery_repo=MessageDeliveryRepository(session),
        account_repo=account_repo,
        eligibility_checker=EligibilityChecker(messaging_window_hours=settings.messaging_window_hours),
        rate_limiter=rate_limiter,
        graph_client=graph_client,
        event_publisher=event_publisher,
        redis_client=redis_client,
    )
    return WorkflowEngine(
        execution_repo=WorkflowExecutionRepository(session),
        registry={},
        event_publisher=event_publisher,
        follow_verification=MetaFollowVerificationService(graph_client=graph_client, account_repo=account_repo),
        follow_gate_prompter=FollowGatePrompter(
            delivery_manager=delivery_manager, account_repo=account_repo, redis_client=redis_client
        ),
        follow_gate_rate_limiter=FollowGateRateLimiter(redis_client, settings=settings),
        redis_client=redis_client,
        follow_gate_default_max_retries=settings.follow_gate_default_max_retries,
        follow_gate_default_timeout_hours=settings.follow_gate_default_timeout_hours,
    )


async def _handle_interaction(signal: InteractionSignal) -> None:
    settings = get_settings()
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
            # WorkflowEngine._start_waiting/_start_follow_gate), not
            # something normal traffic can reach.
            logger.warning(
                "workflow_interaction.waiting_execution_missing_step",
                extra={"interaction_id": signal.interaction_id, "workflow_execution_id": str(execution.id)},
            )
            return

        # FOLLOW_GATE only ever accepts a button tap — there is no typed-
        # reply alternative in this flow (unlike WAIT_FOR_MESSAGE, whose
        # accepted types are creator-configurable per step). A stray
        # typed message while a follow-gate is WAITING is simply ignored,
        # same "left WAITING, not resumed" treatment WAIT_FOR_MESSAGE
        # already gives an unaccepted type.
        accepted_types = (
            [InteractionType.POSTBACK.value]
            if step.step_type == StepType.FOLLOW_GATE
            else step.config.get("interaction_types", DEFAULT_ACCEPTED_INTERACTION_TYPES)
        )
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
            "interaction_id": signal.interaction_id,
        }

        engine = _make_engine(session, settings)
        if step.step_type == StepType.FOLLOW_GATE:
            await engine.resume_follow_gate(execution, step, resolved_by=resolved_by)
        else:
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


async def _log_workflow_interaction_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.workflow_interaction_queue)
    queue = f"{settings.workflow_interaction_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.workflow-interaction-consumer", settings.log_level, protect_credentials=True
    )

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client,
        queue_name=settings.workflow_interaction_queue,
        routing_key=DEAD_LETTER_ROUTING_KEY,
    )

    logger.info("workflow_interaction_consumer.started", extra={"queue": settings.workflow_interaction_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=rabbitmq_client.check_connection,
            dlq_check=lambda: _log_workflow_interaction_dlq_depth(settings),
        )
    )
    try:
        await event_consumer.consume(
            queue_name=settings.workflow_interaction_queue,
            routing_keys=["instagram_message.received", "instagram_postback.received"],
            handler=_dispatch,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
            # Resuming a workflow can send a message through Meta. Handling a cut-off one again could send it twice, so
            # it goes to the dead-letter queue.
            requeue_interrupted=False,
        )
        await serve_until_shutdown(rabbitmq_client)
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
