"""DB/HTTP-polling worker with TWO independent loops sharing one process
(same container, no new compose service):

1. The `SCHEDULED_CHECK`-type `notification_rules` pass (Gate 6) — the
   three confirmed-real "-soon"/"-reached" warnings (subscription
   expiring, Instagram token expiring, usage threshold reached) that have
   no real domain event to consume, per plan §1.2/§7. Each tick calls
   `ScheduledCheckService.run_all`, which calls each of the three real
   peer-service read endpoints once (one batched HTTP call per check,
   never one per user) and hands the results to `RulesEngineService.
   handle_scheduled_check`. `workflow_paused`/`workflow_limit_reached` are
   NOT handled here — the Gate 6 audit confirmed neither has any backing
   state anywhere in the codebase (plan §17 item 6).

2. The manual-campaign fan-out pass (Gate 7) — deliberately a SEPARATE,
   faster-cadence loop (`notification_campaign_poll_interval_seconds`,
   default matching the dispatch worker's own cadence) rather than reusing
   the scheduled-check loop's much longer interval: a campaign's audience
   is already resolved and frozen by the time it reaches SENDING, so
   there's no reason to wait 15 minutes between each `batch_size`-sized
   slice of it. Each tick: (a) flips due SCHEDULED campaigns to SENDING,
   (b) advances every SENDING campaign's batch cursor via `RulesEngine
   Service.dispatch_campaign_batch` — the SAME delivery-creation pipeline
   as everything else, so preferences/PUSH-fan-out/idempotency behave
   identically to an event- or scheduled-check-triggered notification.

Same DB-polling shape as `subscription_worker`/`workflow_worker` — no
RabbitMQ consumption in this container at all.
"""

import asyncio
import contextlib

from app.api.deps import get_notification_campaign_service, get_rules_engine_service, get_scheduled_check_service
from app.core.config import get_settings
from app.db.session import database
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep

logger = get_logger("notification-service.notification_scheduled_poller")


async def _run_scheduled_checks_once() -> dict[str, int]:
    check_service = get_scheduled_check_service()
    async with database.session_scope() as session:
        rules_engine = get_rules_engine_service(session)
        return await check_service.run_all(rules_engine)


async def _run_campaign_tick_once(*, batch_size: int) -> dict:
    async with database.session_scope() as session:
        campaign_service = get_notification_campaign_service(session)
        rules_engine = get_rules_engine_service(session)
        transitioned = await campaign_service.transition_due_scheduled_campaigns()
        processed = await campaign_service.process_sending_campaigns(rules_engine=rules_engine, batch_size=batch_size)
        return {"transitioned_to_sending": transitioned, "batches_processed": processed}


async def _scheduled_checks_loop(*, interval_seconds: int) -> None:
    while not shutdown_requested():
        try:
            results = await _run_scheduled_checks_once()
            logger.info("notification_scheduled_poller.tick", extra={"hits_by_check": results})
        except Exception:
            # A failed tick (e.g. every peer service briefly unreachable)
            # must not crash the worker — the next tick tries again, same
            # resilience posture as the dispatch worker's own tick loop.
            logger.exception("notification_scheduled_poller.tick_failed")
        await shutdown_sleep(interval_seconds)


async def _campaign_loop(*, interval_seconds: int, batch_size: int) -> None:
    while not shutdown_requested():
        try:
            results = await _run_campaign_tick_once(batch_size=batch_size)
            if results["transitioned_to_sending"] or results["batches_processed"]:
                logger.info("notification_scheduled_poller.campaign_tick", extra=results)
        except Exception:
            logger.exception("notification_scheduled_poller.campaign_tick_failed")
        await shutdown_sleep(interval_seconds)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_scheduled_poller", settings.log_level, protect_credentials=True)

    logger.info(
        "notification_scheduled_poller.started",
        extra={
            "scheduled_check_interval_seconds": settings.notification_scheduled_poll_interval_seconds,
            "campaign_interval_seconds": settings.notification_campaign_poll_interval_seconds,
            "campaign_batch_size": settings.notification_campaign_batch_size,
        },
    )
    heartbeat_task = asyncio.create_task(run_heartbeat())
    scheduled_checks_task = asyncio.create_task(
        _scheduled_checks_loop(interval_seconds=settings.notification_scheduled_poll_interval_seconds)
    )
    campaign_task = asyncio.create_task(
        _campaign_loop(
            interval_seconds=settings.notification_campaign_poll_interval_seconds,
            batch_size=settings.notification_campaign_batch_size,
        )
    )
    try:
        await asyncio.gather(scheduled_checks_task, campaign_task)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
