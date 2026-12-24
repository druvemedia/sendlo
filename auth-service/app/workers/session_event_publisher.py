"""`auth-session-event-publisher` (M-A Phase 2): the only process that turns a row of
`auth.session_event_outbox` into a published event on `sendlo.events`.

A session revocation commits its events into the outbox in the same transaction
(`SessionRepository.revoke*(outbox_events=...)`), so the revocation never waits
for, or fails with, RabbitMQ. This worker publishes them:

1. Due PENDING rows, oldest first, ONE ROW PER TRANSACTION: each row is claimed
   with SKIP LOCKED, published, then deleted or rescheduled and committed before
   the next row is claimed. So only the row being published is ever locked (a
   second publisher takes the next row, never the same one), and a crash or
   shutdown loses at most the outcome of that one row, never the row itself.
2. Rebuild the typed event from `EVENT_REGISTRY`. A row that cannot be rebuilt can
   never be published: it is kept as FAILED and logged at error level for an
   operator (runbook). It is never deleted silently.
3. Publish with the stored `event_id` and `require_route=True`: the broker must
   confirm it AND route it to at least one queue, within 10 s. Unroutable (no consumer
   queue bound yet, e.g. during a deployment), broker down, timeout, or any other error: the row
   stays PENDING and is retried with capped backoff (5 s doubling to 60 s), for
   as long as it takes. Publish errors never make a row FAILED.
   A broker-level failure (timeout, lost connection, refused, nack) ends the
   pass at once: while RabbitMQ is away each pass waits for at most one
   publish timeout, instead of one per row in the batch, and the next due row
   is tried on the next pass. Unroutable is a per-message answer from a
   working broker, so the pass goes on with the next row.
4. Published: the row is deleted in its own transaction. If that commit fails
   after the broker accepted the event, the row is published again on a later
   pass with the same `event_id` (at least once); notification-service skips an
   `event_id` it has already applied.

Every `SESSION_EVENT_OUTBOX_BACKLOG_LOG_SECONDS` it logs the backlog (counts and
the oldest pending row's age only), at warning level once the oldest row is older
than `SESSION_EVENT_OUTBOX_STALE_SECONDS` or any row is FAILED.

It runs whatever the switch says: rows written while the switch was on are
drained even after it is turned off.
"""

import asyncio
import contextlib
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.db.session import database
from app.models.session_event_outbox import SessionEventOutbox
from app.repositories.session_event_outbox_repository import SessionEventOutboxRepository
from sendlo_shared.event_bus import EVENT_REGISTRY
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import UnroutableMessageError
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep

logger = get_logger("auth-service.session_event_publisher")

RETRY_BASE_SECONDS = 5
RETRY_MAX_SECONDS = 60
CONNECT_RETRY_SECONDS = 5
# A robust connection that is reconnecting can hold a publish; give up on it and retry the row later.
PUBLISH_TIMEOUT_SECONDS = 10

OUTCOME_PUBLISHED = "published"
OUTCOME_RETRY = "retry_scheduled"
OUTCOME_FAILED = "failed"


async def _process_row(row: SessionEventOutbox, *, repo: SessionEventOutboxRepository) -> tuple[str, bool]:
    """(outcome, broker_unavailable). `broker_unavailable` is True when the publish failed for any reason other
    than the broker answering "unroutable": the caller stops the pass."""
    log_ctx = {"outbox_id": str(row.id), "event_name": row.event_name}
    event_cls = EVENT_REGISTRY.get(row.event_name)
    try:
        if event_cls is None:
            raise LookupError("unknown event_name")
        event = event_cls.model_validate(row.payload)
    except Exception as exc:  # noqa: BLE001 - a row that cannot be rebuilt never becomes publishable
        await repo.mark_failed(row, error_type=type(exc).__name__)
        logger.error("session_event_outbox.unpublishable", extra={**log_ctx, "error_type": type(exc).__name__})
        return OUTCOME_FAILED, False

    try:
        await asyncio.wait_for(event_publisher.publish(event, require_route=True), PUBLISH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - broker down, unroutable, anything: keep it and retry
        attempt = row.publish_attempts + 1
        delay = capped_exponential_backoff_seconds(
            attempt, base_seconds=RETRY_BASE_SECONDS, max_seconds=RETRY_MAX_SECONDS
        )
        await repo.schedule_retry(row, error_type=type(exc).__name__, next_retry_at=utcnow() + timedelta(seconds=delay))
        logger.warning(
            "session_event_outbox.retry_scheduled",
            extra={**log_ctx, "attempt": attempt, "retry_in_seconds": delay, "error_type": type(exc).__name__},
        )
        return OUTCOME_RETRY, not isinstance(exc, UnroutableMessageError)

    await repo.delete_published(row)
    logger.info("session_event_outbox.published", extra={**log_ctx, "event_id": event.event_id})
    return OUTCOME_PUBLISHED, False


async def run_once(*, settings: Settings | None = None) -> list[str]:
    """Up to `SESSION_EVENT_OUTBOX_BATCH_SIZE` due rows, oldest first, each claimed, published and committed in
    its own transaction (only that row is locked while RabbitMQ is waited for). Stops early when nothing is due or
    after the first broker-level failure. Returns each processed row's outcome."""
    settings = settings or get_settings()
    outcomes: list[str] = []
    for _ in range(settings.session_event_outbox_batch_size):
        async with database.session_scope() as session:
            repo = SessionEventOutboxRepository(session)
            due = await repo.list_due(limit=1, now=utcnow())
            if not due:
                break
            outcome, broker_unavailable = await _process_row(due[0], repo=repo)
        outcomes.append(outcome)
        if broker_unavailable:
            break
    return outcomes


async def log_backlog(*, settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    async with database.session_scope() as session:
        backlog = await SessionEventOutboxRepository(session).backlog()
    oldest_age = (
        (utcnow() - backlog.oldest_pending_created_at).total_seconds()
        if backlog.oldest_pending_created_at is not None else 0.0
    )
    record = {
        "pending_count": backlog.pending_count,
        "oldest_pending_age_seconds": round(oldest_age, 1),
        "failed_count": backlog.failed_count,
    }
    stale = oldest_age > settings.session_event_outbox_stale_seconds or backlog.failed_count > 0
    (logger.warning if stale else logger.info)("session_event_outbox.backlog", extra=record)
    return record


async def _connect() -> None:
    """A broker that is down at start-up is waited for, not a crash: rows stay safe in the outbox."""
    while not shutdown_requested():
        try:
            await rabbitmq_client.connect()
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("session_event_publisher.connect_failed", extra={"error_type": type(exc).__name__})
            await shutdown_sleep(CONNECT_RETRY_SECONDS)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(
        f"{settings.service_name}.session-event-publisher", settings.log_level, protect_credentials=True
    )
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "session_event_publisher.started",
        extra={"poll_interval_seconds": settings.session_event_outbox_poll_interval_seconds},
    )
    try:
        await _connect()
        loop = asyncio.get_running_loop()
        next_backlog_log = 0.0
        while not shutdown_requested():
            outcomes: list[str] = []
            try:
                outcomes = await run_once(settings=settings)
            except Exception:  # noqa: BLE001 - a failed pass (e.g. database away) must not kill the worker
                logger.exception("session_event_publisher.pass_failed")
            if loop.time() >= next_backlog_log:
                with contextlib.suppress(Exception):
                    await log_backlog(settings=settings)
                next_backlog_log = loop.time() + settings.session_event_outbox_backlog_log_seconds
            if OUTCOME_PUBLISHED not in outcomes:
                await shutdown_sleep(settings.session_event_outbox_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
