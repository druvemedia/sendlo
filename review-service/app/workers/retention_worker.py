"""RC-7: the Review Collector retention worker.

Runs as its own process (`review-retention-worker` in docker-compose),
separate from `review-event-publisher` — retention is maintenance, not
latency-sensitive event delivery, and a slow bulk UPDATE/DELETE here must
never stall event publishing. Postgres only: no RabbitMQ, no Redis.

Per tick (`run_once`), in bounded batches with ONE transaction per batch
(`SELECT ... FOR UPDATE SKIP LOCKED` makes concurrent instances safe):

  1. Redact aged sessions' customer content (see `RetentionService`).
  2. Prune long-PUBLISHED `review_outbox` rows.
  3. Prune aged `questionnaire_generation_attempts` diagnostic rows (PH-1-E).

A failing batch is logged and ends that phase for the tick; the same rows
are re-selected next tick (both passes are idempotent). One poison row can
never wedge the worker.

RC-9: `run_forever` traps `SIGTERM` locally (no `shared-lib` change) so
`docker stop` lets the current wait break immediately and the existing
`finally:` cleanup (heartbeat cancel, engine dispose) run, instead of the
OS killing the process outright. No change to `run_once`, batch limits,
transaction boundaries, or per-batch failure isolation.

Same `run_once` / `run_forever` shape as `review_event_publisher.py`.
"""

import asyncio
import contextlib
import signal

from app.core.config import Settings, get_settings
from app.db.session import database
from app.repositories.retention_repository import RetentionRepository
from app.services.retention_service import RetentionService, RetentionStats
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("review-service.retention_worker")


async def run_once(*, settings: Settings | None = None) -> RetentionStats:
    """One retention tick. Returns what it did.

    Split out from `run_forever` so tests can drive exactly one pass.
    """
    settings = settings or get_settings()
    started = utcnow()
    stats = RetentionStats()

    for _ in range(settings.retention_max_batches_per_tick):
        try:
            async with database.session_scope() as session:
                svc = RetentionService(
                    settings=settings, repo=RetentionRepository(session)
                )
                redacted = await svc.redact_batch()
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("review_retention.redact_batch_failed")
            break
        if redacted == 0:
            break
        stats.sessions_redacted += redacted
        stats.redact_batches += 1

    for _ in range(settings.retention_max_batches_per_tick):
        try:
            async with database.session_scope() as session:
                svc = RetentionService(
                    settings=settings, repo=RetentionRepository(session)
                )
                pruned = await svc.prune_outbox_batch()
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("review_retention.outbox_prune_batch_failed")
            break
        if pruned == 0:
            break
        stats.outbox_pruned += pruned
        stats.outbox_batches += 1

    # PH-1-E: prune aged questionnaire_generation_attempts diagnostic rows.
    # Same bounded-batch / one-transaction-per-batch / poison-row isolation
    # shape as the two passes above.
    for _ in range(settings.retention_max_batches_per_tick):
        try:
            async with database.session_scope() as session:
                svc = RetentionService(
                    settings=settings, repo=RetentionRepository(session)
                )
                pruned = await svc.prune_generation_attempts_batch()
        except Exception:  # noqa: BLE001 - isolate a bad batch; retried next tick
            logger.exception("review_retention.generation_attempts_prune_batch_failed")
            break
        if pruned == 0:
            break
        stats.generation_attempts_pruned += pruned
        stats.generation_attempt_batches += 1

    logger.info(
        "review_retention.sweep_complete",
        extra={
            "sessions_redacted": stats.sessions_redacted,
            "outbox_pruned": stats.outbox_pruned,
            "generation_attempts_pruned": stats.generation_attempts_pruned,
            "redact_batches": stats.redact_batches,
            "outbox_batches": stats.outbox_batches,
            "generation_attempt_batches": stats.generation_attempt_batches,
            "duration_ms": int((utcnow() - started).total_seconds() * 1000),
        },
    )
    return stats


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.retention-worker", settings.log_level, protect_credentials=True)

    # RC-8: reflect actual Postgres reachability in the heartbeat, the same
    # way `review_event_publisher` reflects RabbitMQ via
    # `is_healthy=rabbitmq_client.check_connection` — without it, a Postgres
    # outage lets each batch's own try/except (which exists to isolate one
    # bad batch, not to hide a dead dependency) keep the tick loop alive and
    # touching the heartbeat file while no retention work is actually
    # getting done.
    heartbeat_task = asyncio.create_task(
        run_heartbeat(is_healthy=database.check_connection)
    )
    logger.info(
        "review_retention_worker.started",
        extra={
            "poll_interval": settings.retention_poll_interval_seconds,
            "redact_after_days": settings.retention_redact_after_days,
            "outbox_published_after_days": settings.retention_outbox_published_after_days,
        },
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("review_retention_worker.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            try:
                stats = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed tick must not kill the worker
                logger.exception("review_retention.tick_failed")
                stats = RetentionStats()
            if stats.total_processed == 0:
                # Interruptible sleep: a SIGTERM sets `shutdown` and this
                # returns immediately instead of waiting out the full
                # (up to 1h) poll interval.
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.retention_poll_interval_seconds
                    )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
