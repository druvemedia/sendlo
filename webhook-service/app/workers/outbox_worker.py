"""The transactional outbox worker: the only thing that turns a stored
`webhook.events` row into a published `CommentReceivedEvent`.

Runs as its own process (see `__main__` below / the `outbox-worker` service
in docker-compose), separate from the API process — a crash or slow poll
loop here must never affect webhook ingestion, and vice versa.

Flow per due row:
  1. Resolve `instagram_user_id` -> Sendlo account via the Redis cache
     instagram-service maintains (`sendlo_shared.cache.instagram_account`) —
     no synchronous HTTP call to instagram-service.
  2. If resolved, publish `CommentReceivedEvent`; mark PUBLISHED.
  3. If unresolved or publish fails, apply exponential backoff
     (`next_retry_at`) and record `last_error`; after
     `outbox_max_publish_attempts` give up and mark FAILED.
"""

import asyncio
import contextlib
from datetime import timedelta

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from sendlo_shared.cache import (
    InstagramAccountCacheEntry,
    WhatsAppAccountCacheEntry,
    instagram_account_cache_key,
    whatsapp_account_cache_key,
)
from sendlo_shared.constants import DEFAULT_EVENTS_EXCHANGE
from sendlo_shared.event_bus import (
    CommentReceivedEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
    WhatsAppMessageReceivedEvent,
    WhatsAppMessageStatusEvent,
)
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds, utcnow
from sendlo_shared.worker_shutdown import run_worker, shutdown_requested, shutdown_sleep, until_shutdown

# Every event this worker publishes goes out under one of these routing
# keys, keyed by the stored row's `meta_field` — named explicitly so the
# structured logging below can report it without hardcoding a duplicate
# literal at each log call site.
COMMENT_RECEIVED_ROUTING_KEY = "comment.received"
MESSAGE_RECEIVED_ROUTING_KEY = "instagram_message.received"
POSTBACK_RECEIVED_ROUTING_KEY = "instagram_postback.received"
WHATSAPP_MESSAGE_RECEIVED_ROUTING_KEY = "whatsapp_message.received"
WHATSAPP_MESSAGE_STATUS_ROUTING_KEY = "whatsapp_message.status_updated"
_ROUTING_KEY_BY_FIELD = {
    "comments": COMMENT_RECEIVED_ROUTING_KEY,
    "messages": MESSAGE_RECEIVED_ROUTING_KEY,
    "messaging_postbacks": POSTBACK_RECEIVED_ROUTING_KEY,
    "whatsapp_messages": WHATSAPP_MESSAGE_RECEIVED_ROUTING_KEY,
    "whatsapp_statuses": WHATSAPP_MESSAGE_STATUS_ROUTING_KEY,
}
_EVENT_NAME_BY_FIELD = {
    "comments": CommentReceivedEvent.model_fields["event_name"].default,
    "messages": InstagramMessageReceivedEvent.model_fields["event_name"].default,
    "messaging_postbacks": InstagramPostbackReceivedEvent.model_fields["event_name"].default,
    "whatsapp_messages": WhatsAppMessageReceivedEvent.model_fields["event_name"].default,
    "whatsapp_statuses": WhatsAppMessageStatusEvent.model_fields["event_name"].default,
}

logger = get_logger("webhook-service.outbox_worker")


async def _resolve_account(instagram_user_id: str | None) -> InstagramAccountCacheEntry | None:
    if instagram_user_id is None:
        return None
    cached = await redis_client.get_json(instagram_account_cache_key(instagram_user_id))
    if cached is None:
        return None
    entry = InstagramAccountCacheEntry.model_validate(cached)
    return entry if entry.connected else None


async def _resolve_whatsapp_account(phone_number_id: str | None) -> WhatsAppAccountCacheEntry | None:
    """Same shape/reasoning as `_resolve_account`, keyed by `phone_number_id`
    instead of `instagram_user_id` — see
    `sendlo_shared.cache.whatsapp_account`'s module docstring for why this
    is a Redis lookup, not a synchronous call to whatsapp-service.
    """
    if phone_number_id is None:
        return None
    cached = await redis_client.get_json(whatsapp_account_cache_key(phone_number_id))
    if cached is None:
        return None
    entry = WhatsAppAccountCacheEntry.model_validate(cached)
    return entry if entry.connected else None


def _extract_commenter_username(payload: dict, comment_id: str | None) -> str | None:
    """Meta's raw payload (stored verbatim in `event.payload`) sometimes
    includes a username on the comment's `from` object; the columns
    extracted onto `Event` at ingestion time (Milestone 5) didn't carry it
    since nothing needed it yet. Milestone 7's message templates do
    (`{{username}}`), so this re-derives it from the JSONB already on hand
    rather than adding a new webhook-service column/migration for one field.
    """
    if comment_id is None:
        return None
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if value.get("id") == comment_id:
                return value.get("from", {}).get("username")
    return None


def _event_log_context(event: Event) -> dict:
    """Common structured fields every failure/retry log line should carry —
    enough to diagnose an incident from logs alone, without a manual DB
    query (see the "No connected account found" incident this was written
    after, where the retry logs alone didn't say which account/comment was
    actually stuck).
    """
    return {
        "event_id": str(event.id),
        "event_name": _EVENT_NAME_BY_FIELD.get(
            event.meta_field, CommentReceivedEvent.model_fields["event_name"].default
        ),
        "routing_key": _ROUTING_KEY_BY_FIELD.get(event.meta_field, COMMENT_RECEIVED_ROUTING_KEY),
        "exchange": DEFAULT_EVENTS_EXCHANGE,
        "instagram_user_id": event.instagram_user_id,
        "comment_id": event.comment_id,
        "meta_message_id": event.meta_message_id,
        "postback_mid": event.postback_mid,
        # Deliberately omits whatsapp_contact_wa_id (a customer phone
        # number) and whatsapp_message_text (message content) — the
        # message id alone is enough to diagnose a stuck event from logs.
        "whatsapp_message_id": event.whatsapp_message_id,
        "whatsapp_status": event.whatsapp_status,
    }


async def _handle_failure(
    event: Event, *, event_repo: EventRepository, settings: Settings, error: str
) -> None:
    attempt_number = event.publish_attempts + 1
    if attempt_number >= settings.outbox_max_publish_attempts:
        await event_repo.mark_failed(event, error=error)
        logger.error(
            "outbox.failed_permanently",
            extra={**_event_log_context(event), "attempts": attempt_number, "error": error},
        )
        return

    delay = capped_exponential_backoff_seconds(attempt_number)
    await event_repo.schedule_retry(event, error=error, next_retry_at=utcnow() + timedelta(seconds=delay))
    logger.warning(
        "outbox.retry_scheduled",
        extra={
            **_event_log_context(event),
            "attempt": attempt_number,
            "retry_in_seconds": delay,
            "error": error,
        },
    )


async def _process_whatsapp_message_event(
    event: Event, *, event_repo: EventRepository, settings: Settings
) -> None:
    """Kept as its own function rather than folded into the Instagram
    if/elif/else chain below — WhatsApp resolves accounts via a completely
    different cache/key (`phone_number_id`, not `instagram_user_id`), so
    sharing that chain's single `_resolve_account` call at the top would
    resolve nothing for a WhatsApp row and misreport it as an Instagram
    account-resolution failure.
    """
    whatsapp_account = await _resolve_whatsapp_account(event.whatsapp_phone_number_id)
    if whatsapp_account is None:
        # Same posture as the Instagram cache-miss branch below: not an
        # exception, a clean "no connected account" outcome, logged with
        # enough context to tell whether the account's cache mapping needs
        # rebuilding rather than assuming it's transient.
        await _handle_failure(
            event,
            event_repo=event_repo,
            settings=settings,
            error=f"No connected WhatsApp account found for phone_number_id={event.whatsapp_phone_number_id!r}",
        )
        return

    try:
        await event_publisher.publish(
            WhatsAppMessageReceivedEvent(
                correlation_id=str(event.id),
                whatsapp_account_id=whatsapp_account.whatsapp_account_id,
                contact_wa_id=event.whatsapp_contact_wa_id or "",
                contact_name=event.whatsapp_contact_name,
                wa_message_id=event.whatsapp_message_id or "",
                message_type=event.whatsapp_message_type or "",
                text_body=event.whatsapp_message_text,
                message_timestamp=event.whatsapp_message_timestamp or event.created_at,
            )
        )
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any publish failure
        logger.exception(
            "outbox.publish_failed",
            extra={**_event_log_context(event), "attempt": event.publish_attempts + 1, "exception_type": type(exc).__name__},
        )
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=str(exc))
        return

    await event_repo.mark_published(event)
    logger.info("outbox.published", extra=_event_log_context(event))


async def _process_whatsapp_status_event(
    event: Event, *, event_repo: EventRepository, settings: Settings
) -> None:
    """Same resolution shape as `_process_whatsapp_message_event` — a
    status update still needs to know *which Sendlo account* it belongs to
    (for `WhatsAppMessageStatusEvent.whatsapp_account_id`), resolved the
    identical way via `phone_number_id`.
    """
    whatsapp_account = await _resolve_whatsapp_account(event.whatsapp_phone_number_id)
    if whatsapp_account is None:
        await _handle_failure(
            event,
            event_repo=event_repo,
            settings=settings,
            error=f"No connected WhatsApp account found for phone_number_id={event.whatsapp_phone_number_id!r}",
        )
        return

    try:
        await event_publisher.publish(
            WhatsAppMessageStatusEvent(
                correlation_id=str(event.id),
                whatsapp_account_id=whatsapp_account.whatsapp_account_id,
                wa_message_id=event.whatsapp_message_id or "",
                status=event.whatsapp_status or "",
                status_timestamp=event.whatsapp_status_timestamp or event.created_at,
                failed_reason=event.whatsapp_failed_reason,
            )
        )
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any publish failure
        logger.exception(
            "outbox.publish_failed",
            extra={**_event_log_context(event), "attempt": event.publish_attempts + 1, "exception_type": type(exc).__name__},
        )
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=str(exc))
        return

    await event_repo.mark_published(event)
    logger.info("outbox.published", extra=_event_log_context(event))


async def _process_event(event: Event, *, event_repo: EventRepository, settings: Settings) -> None:
    if event.meta_field == "whatsapp_messages":
        await _process_whatsapp_message_event(event, event_repo=event_repo, settings=settings)
        return
    if event.meta_field == "whatsapp_statuses":
        await _process_whatsapp_status_event(event, event_repo=event_repo, settings=settings)
        return

    account = await _resolve_account(event.instagram_user_id)

    if account is None:
        # Not an exception — a clean cache miss (`_resolve_account` found
        # no Redis entry, or an entry with `connected=False`). Logged with
        # the same structured context as a genuine publish failure below,
        # so an operator can tell from the log line alone whether an
        # account's cache mapping needs rebuilding
        # (`python -m app.workers.rebuild_instagram_account_cache` in
        # instagram-service) rather than assuming it's transient.
        await _handle_failure(
            event,
            event_repo=event_repo,
            settings=settings,
            error=f"No connected account found for instagram_user_id={event.instagram_user_id!r}",
        )
        return

    try:
        if event.meta_field == "messaging_postbacks":
            await event_publisher.publish(
                InstagramPostbackReceivedEvent(
                    correlation_id=str(event.id),
                    instagram_account_id=account.instagram_account_id,
                    sender_id=event.sender_instagram_id or "",
                    payload=event.postback_payload or "",
                    title=event.postback_title or "",
                    mid=event.postback_mid or "",
                )
            )
        elif event.meta_field == "messages":
            await event_publisher.publish(
                InstagramMessageReceivedEvent(
                    correlation_id=str(event.id),
                    instagram_account_id=account.instagram_account_id,
                    sender_id=event.sender_instagram_id or "",
                    message_id=event.meta_message_id or "",
                    text=event.message_text or "",
                )
            )
        else:
            await event_publisher.publish(
                CommentReceivedEvent(
                    correlation_id=str(event.id),
                    instagram_account_id=account.instagram_account_id,
                    media_id=event.media_id or "",
                    comment_id=event.comment_id or "",
                    commenter_instagram_id=event.commenter_instagram_id or "",
                    comment_text=event.comment_text or "",
                    commenter_username=_extract_commenter_username(event.payload, event.comment_id),
                )
            )
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any publish failure
        # A REAL exception (Pydantic validation, RabbitMQ channel error,
        # etc.) — unlike the cache-miss branch above, this one gets the
        # full traceback via `logger.exception`, not just `str(exc)` (which
        # for some exception types is only the missing key/attribute, not
        # where it happened).
        logger.exception(
            "outbox.publish_failed",
            extra={**_event_log_context(event), "attempt": event.publish_attempts + 1, "exception_type": type(exc).__name__},
        )
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=str(exc))
        return

    await event_repo.mark_published(event)
    logger.info("outbox.published", extra=_event_log_context(event))


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of due PENDING events. Returns how many were attempted.

    Split out from `run_forever` so tests (and anything else) can drive
    exactly one pass deterministically instead of managing a long-running loop.
    """
    settings = settings or get_settings()

    async with database.session_scope() as session:
        event_repo = EventRepository(session)
        due_events = await event_repo.list_due(limit=settings.outbox_batch_size)

        for event in until_shutdown(due_events):
            await _process_event(event, event_repo=event_repo, settings=settings)
            # One commit per event: a shutdown that cuts off a later one must not cause this one to be published again.
            await session.commit()

        return len(due_events)


#: Bounds for the startup-connect retry and the failed-pass backoff (seconds).
_CONNECT_BACKOFF_BASE, _CONNECT_BACKOFF_MAX = 2, 60
_PASS_BACKOFF_BASE, _PASS_BACKOFF_MAX = 5, 120


async def _connect_with_retry() -> None:
    """Sendlo V1.1 remediation: a broker that is not up yet (cold start,
    RabbitMQ restart) used to make `connect_robust` raise straight out of
    `run_forever`, so the container exited and `restart: unless-stopped`
    produced a restart loop. Retry with capped backoff instead; the
    heartbeat file is not touched until connected, so the healthcheck still
    reports the worker unhealthy meanwhile."""
    attempt = 0
    while True:
        attempt += 1
        try:
            await rabbitmq_client.connect()
            return
        except Exception as exc:  # noqa: BLE001 — any connect failure is retried
            delay = capped_exponential_backoff_seconds(
                attempt, base_seconds=_CONNECT_BACKOFF_BASE, max_seconds=_CONNECT_BACKOFF_MAX
            )
            logger.warning(
                "outbox_worker.broker_connect_failed",
                extra={"attempt": attempt, "retry_in_seconds": delay, "exception_type": type(exc).__name__},
            )
            await asyncio.sleep(delay)


async def run_pass_safely(*, settings: Settings, consecutive_failures: int) -> tuple[int, int]:
    """One pass that never kills the process (Sendlo V1.1 remediation): a
    transient DB/broker error is logged and backed off, instead of
    propagating out of `run_forever` and restart-looping the container.
    Returns `(processed, consecutive_failures)`."""
    try:
        return await run_once(settings=settings), 0
    except Exception as exc:  # noqa: BLE001 — one bad pass must not end the worker
        consecutive_failures += 1
        delay = capped_exponential_backoff_seconds(
            consecutive_failures, base_seconds=_PASS_BACKOFF_BASE, max_seconds=_PASS_BACKOFF_MAX
        )
        logger.error(
            "outbox_worker.pass_failed",
            extra={
                "consecutive_failures": consecutive_failures,
                "retry_in_seconds": delay,
                "exception_type": type(exc).__name__,
            },
        )
        await shutdown_sleep(delay)
        return 0, consecutive_failures


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.outbox-worker", settings.log_level)

    await _connect_with_retry()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    logger.info(
        "outbox_worker.started", extra={"poll_interval": settings.outbox_poll_interval_seconds}
    )

    consecutive_failures = 0
    try:
        while not shutdown_requested():
            processed, consecutive_failures = await run_pass_safely(
                settings=settings, consecutive_failures=consecutive_failures
            )
            if processed == 0 and consecutive_failures == 0:
                await shutdown_sleep(settings.outbox_poll_interval_seconds)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
