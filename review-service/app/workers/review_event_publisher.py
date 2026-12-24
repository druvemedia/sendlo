"""The transactional outbox worker: the only thing that turns a stored
`review.review_outbox` row into a published `review.*` domain event.

Runs as its own process (the `review-event-publisher` service in
docker-compose), separate from the API process — a slow or wedged
RabbitMQ connection here must never affect the public review flow, and
vice versa. Same `run_once` / `run_forever` shape as
`webhook-service/app/workers/outbox_worker.py`.

Per due PENDING row:
  1. Rebuild the typed event from `EVENT_REGISTRY[row.event_name]`.
     A row that won't deserialize is a permanent failure (FAILED) — a
     malformed payload will never publish, retrying wastes cycles.
  2. Publish it. On a transient publish error, apply capped exponential
     backoff (`next_retry_at`); after `outbox_max_publish_attempts`, FAILED.
  3. On success, PUBLISHED.

RC-9: `run_forever` traps `SIGTERM` locally (no `shared-lib` change) so
`docker stop` lets the current wait break immediately and the existing
`finally:` cleanup (heartbeat cancel, RabbitMQ/Redis close, engine
dispose) run, instead of the OS killing the process outright. No change
to `run_once` or its per-row error handling in `_process_row`.
"""

import asyncio
import contextlib
import signal
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from sendlo_shared.event_bus import EVENT_REGISTRY
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow

logger = get_logger("review-service.review_event_publisher")


async def _process_row(
    row: ReviewOutbox, *, repo: ReviewOutboxRepository, settings: Settings
) -> None:
    log_ctx = {"outbox_id": str(row.id), "event_name": row.event_name, "correlation_id": row.correlation_id}

    event_cls = EVENT_REGISTRY.get(row.event_name)
    if event_cls is None:
        await repo.mark_failed(row, error=f"unknown event_name {row.event_name!r}", now=utcnow())
        logger.error("review_outbox.unknown_event", extra=log_ctx)
        return
    try:
        event = event_cls.model_validate(row.payload)
    except Exception as exc:  # noqa: BLE001 - a bad payload never becomes valid
        await repo.mark_failed(row, error=f"deserialize failed: {stored_error_text(exc)}", now=utcnow())
        logger.exception("review_outbox.deserialize_failed", extra=log_ctx)
        return

    try:
        await event_publisher.publish(event)
    except Exception as exc:  # noqa: BLE001 - record any publish failure
        attempt = row.publish_attempts + 1
        if attempt >= settings.outbox_max_publish_attempts:
            await repo.mark_failed(row, error=stored_error_text(exc), now=utcnow())
            logger.error("review_outbox.failed_permanently", extra={**log_ctx, "attempts": attempt})
            return
        delay = capped_exponential_backoff_seconds(attempt)
        await repo.schedule_retry(row, error=stored_error_text(exc), next_retry_at=utcnow() + timedelta(seconds=delay))
        logger.warning(
            "review_outbox.retry_scheduled",
            extra={**log_ctx, "attempt": attempt, "retry_in_seconds": delay},
        )
        return

    await repo.mark_published(row, now=utcnow())
    logger.info("review_outbox.published", extra=log_ctx)


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of due PENDING rows. Returns how many were attempted.

    Split out from `run_forever` so tests can drive exactly one pass.
    """
    settings = settings or get_settings()
    async with database.session_scope() as session:
        repo = ReviewOutboxRepository(session)
        due = await repo.list_due(limit=settings.outbox_batch_size, now=utcnow())
        for row in due:
            await _process_row(row, repo=repo, settings=settings)
        return len(due)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.review-event-publisher", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "review_event_publisher.started",
        extra={"poll_interval": settings.outbox_poll_interval_seconds},
    )

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("review_event_publisher.sigterm_received")
        shutdown.set()

    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)

    try:
        while not shutdown.is_set():
            processed = await run_once(settings=settings)
            if processed == 0:
                # Interruptible sleep: a SIGTERM sets `shutdown` and this
                # returns immediately instead of waiting out the full
                # poll interval.
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit for clarity
                    await asyncio.wait_for(
                        shutdown.wait(), timeout=settings.outbox_poll_interval_seconds
                    )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    asyncio.run(run_forever())
