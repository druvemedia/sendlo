"""Polls `instagram.workflow_executions` for non-terminal rows and advances
each by one step via `WorkflowEngine`. Same poll/backoff shape as
`dm_delivery_worker.py`, generalized: that worker advances a single-step
`MessageDelivery` to completion in one call; this one advances a
multi-step `WorkflowExecution` one step per pass, relying on its own
non-terminal status to be picked up again next pass for the following step.

Runs as its own process (see `__main__` below / the `workflow-worker`
service in docker-compose), separate from the API process and both
consumers — a slow Meta API call here must never affect intake of new
matched events, and vice versa.
"""

import asyncio
import contextlib

from app.core.config import Settings, get_settings
from app.core.graph_client import graph_client
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.message_delivery_repository import MessageDeliveryRepository
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility_checker import EligibilityChecker
from app.services.executor_registry import build_executor_registry
from app.services.follow_gate_prompter import FollowGatePrompter
from app.services.follow_gate_rate_limiter import FollowGateRateLimiter
from app.services.follow_verification import MetaFollowVerificationService
from app.services.meta_call_guard import MetaCallGuard
from app.services.rate_limiter import MetaRateLimiter
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

logger = get_logger("instagram-service.workflow_worker")


def _make_engine(session, settings: Settings) -> WorkflowEngine:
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
    guard = MetaCallGuard(account_repo=account_repo, rate_limiter=rate_limiter)
    return WorkflowEngine(
        execution_repo=WorkflowExecutionRepository(session),
        registry=build_executor_registry(
            delivery_manager=delivery_manager,
            graph_client=graph_client,
            guard=guard,
            redis_client=redis_client,
            event_publisher=event_publisher,
        ),
        event_publisher=event_publisher,
        # Follow to Get Link — the WAIT step of a FOLLOW_GATE (advance()'s
        # `_start_follow_gate`) is reached here (workflow_worker); the
        # RESUME half (`resume_follow_gate`) is reached from
        # workflow_interaction_consumer instead, which builds its own
        # identically-wired engine — see that module.
        follow_verification=MetaFollowVerificationService(graph_client=graph_client, account_repo=account_repo),
        follow_gate_prompter=FollowGatePrompter(
            delivery_manager=delivery_manager, account_repo=account_repo, redis_client=redis_client
        ),
        follow_gate_rate_limiter=FollowGateRateLimiter(redis_client, settings=settings),
        redis_client=redis_client,
        follow_gate_default_max_retries=settings.follow_gate_default_max_retries,
        follow_gate_default_timeout_hours=settings.follow_gate_default_timeout_hours,
    )


async def run_once(*, settings: Settings | None = None) -> int:
    """Advance one batch of due executions by one step each. Returns how
    many were attempted — split out from `run_forever` so tests can drive
    exactly one pass deterministically, same reasoning as `dm_delivery_worker`.
    """
    settings = settings or get_settings()

    async with database.session_scope() as session:
        execution_repo = WorkflowExecutionRepository(session)
        engine = _make_engine(session, settings)
        due_executions = await execution_repo.list_due(limit=settings.workflow_batch_size)

        for execution in until_shutdown(due_executions):
            await engine.advance(execution)
            # One commit per step: a shutdown that cuts off a later step must not roll back a DM already sent.
            await session.commit()

        if shutdown_requested():
            return len(due_executions)
        timed_out = await engine.sweep_expired_waits(limit=settings.workflow_batch_size)

        return len(due_executions) + timed_out


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.workflow-worker", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info("workflow_worker.started", extra={"poll_interval": settings.workflow_poll_interval_seconds})

    try:
        while not shutdown_requested():
            processed = await run_once(settings=settings)
            if processed == 0:
                await shutdown_sleep(settings.workflow_poll_interval_seconds)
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
