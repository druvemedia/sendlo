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

WhatsApp only (WA-3): an event for a number its owner disconnected is HELD
instead, and `release_held` delivers it in order after the reconnection.
A WhatsApp event not delivered within the retention period, for whatever
reason, is never delivered any more, and `expire_held` deletes its content.
"""

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta

from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.rabbitmq import event_publisher, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.models.event import WHATSAPP_META_FIELDS, WHATSAPP_OWN_PAYLOAD_VERSION, Event
from app.repositories.event_repository import EventRepository
from app.services.payload_parser import parse_whatsapp_message_events
from app.services.whatsapp_retention import own_payload, retention_cutoff
from app.services.whatsapp_routing import REASON_DISCONNECTED, REASON_MISSING, read_routing_entry
from sendlo_shared.cache import (
    InstagramAccountCacheEntry,
    instagram_account_cache_key,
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
from sendlo_shared.logging.privacy import message_ref, stored_error_text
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

_EXPIRY_INTERVAL_SECONDS = 60 * 60
_EXPIRY_RETRY_SECONDS = 60
_EXPIRY_BATCH_SIZE = 500
_REDUCE_BATCH_SIZE = 100  # these rows are loaded, with payloads of any size


async def _resolve_account(instagram_user_id: str | None) -> InstagramAccountCacheEntry | None:
    if instagram_user_id is None:
        return None
    cached = await redis_client.get_json(instagram_account_cache_key(instagram_user_id))
    if cached is None:
        return None
    entry = InstagramAccountCacheEntry.model_validate(cached)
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
        "meta_message_id": message_ref(event.meta_message_id),
        "postback_mid": message_ref(event.postback_mid),
        # Deliberately omits whatsapp_contact_wa_id (a customer phone
        # number) and whatsapp_message_text (message content) — the
        # reference to the message id alone is enough to diagnose a stuck event from logs.
        "whatsapp_message_id": message_ref(event.whatsapp_message_id),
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


def _whatsapp_contact_identity(event: Event) -> tuple[str | None, str | None]:
    """The customer's user id and username. Read from the stored webhook, so events stored before WA5-1a have them
    too, and no column is needed."""
    for message in parse_whatsapp_message_events(event.payload):
        if message.wa_message_id == event.whatsapp_message_id:
            return message.contact_user_id, message.contact_username
    return None, None


def _whatsapp_domain_event(event: Event, account_id: str) -> WhatsAppMessageReceivedEvent | WhatsAppMessageStatusEvent:
    if event.meta_field == "whatsapp_messages":
        contact_user_id, contact_username = _whatsapp_contact_identity(event)
        return WhatsAppMessageReceivedEvent(
            correlation_id=str(event.id),
            whatsapp_account_id=account_id,
            contact_wa_id=event.whatsapp_contact_wa_id or None,
            contact_name=event.whatsapp_contact_name,
            contact_user_id=contact_user_id,
            contact_username=contact_username,
            wa_message_id=event.whatsapp_message_id or "",
            message_type=event.whatsapp_message_type or "",
            text_body=event.whatsapp_message_text,
            message_timestamp=event.whatsapp_message_timestamp or event.created_at,
        )
    return WhatsAppMessageStatusEvent(
        correlation_id=str(event.id),
        whatsapp_account_id=account_id,
        wa_message_id=event.whatsapp_message_id or "",
        status=event.whatsapp_status or "",
        status_timestamp=event.whatsapp_status_timestamp or event.created_at,
        failed_reason=event.whatsapp_failed_reason,
    )


async def _publish_whatsapp(event: Event, account_id: str) -> None:
    # Without a bound queue (whatsapp-inbound-consumer never started) RabbitMQ would confirm and
    # discard the event, and this row would be marked PUBLISHED.
    await event_publisher.publish(_whatsapp_domain_event(event, account_id), require_route=True)


async def _process_whatsapp_event(event: Event, *, event_repo: EventRepository, settings: Settings) -> None:
    """Kept as its own function rather than folded into the Instagram
    if/elif/else chain below — WhatsApp resolves accounts via a completely
    different cache/key (`phone_number_id`, not `instagram_user_id`), so
    sharing that chain's single `_resolve_account` call at the top would
    resolve nothing for a WhatsApp row and misreport it as an Instagram
    account-resolution failure. Messages and delivery statuses resolve the
    identical way.
    """
    entry = await read_routing_entry(redis_client, event.whatsapp_phone_number_id)
    if not await event_repo.claim_whatsapp(event, received_after=retention_cutoff(settings)):
        logger.info("outbox.skipped_no_longer_due", extra=_event_log_context(event))
        return
    if entry is None:
        # Same posture as the Instagram cache-miss branch below: not an
        # exception, a clean "no connected account" outcome. A missing
        # entry is repaired by whatsapp-service within about a minute, so
        # the next retry normally succeeds; one that still ends FAILED can
        # be put back with `/internal/events/whatsapp/requeue`.
        await _handle_failure(
            event,
            event_repo=event_repo,
            settings=settings,
            error=(
                f"No connected WhatsApp account found for phone_number_id={event.whatsapp_phone_number_id!r} "
                f"{REASON_MISSING}"
            ),
        )
        return

    account_id = uuid.UUID(entry.whatsapp_account_id)
    if not entry.connected:
        await event_repo.hold(event, account_id=account_id, reason=REASON_DISCONNECTED)
        logger.info("outbox.held", extra=_event_log_context(event))
        return
    if await event_repo.has_held(account_id):
        # Reconnected, but older messages are still waiting: go behind them.
        await event_repo.hold(event, account_id=account_id, reason="(waiting for older held messages)")
        return

    try:
        await _publish_whatsapp(event, entry.whatsapp_account_id)
    except Exception as exc:  # noqa: BLE001 - genuinely want to catch/record any publish failure
        logger.exception(
            "outbox.publish_failed",
            extra={**_event_log_context(event), "attempt": event.publish_attempts + 1, "exception_type": type(exc).__name__},
        )
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=stored_error_text(exc))
        return

    await event_repo.mark_published(event)
    logger.info("outbox.published", extra=_event_log_context(event))


async def _release_held_for(account_id: uuid.UUID, *, received_after: datetime, limit: int) -> int:
    """Publish the account's oldest held events in order. Stops at the first one that can't be published, so nothing
    overtakes it; that one is tried again later, for as long as it takes. A repeat is harmless: whatsapp-service
    stores a message id once."""
    released = 0
    async with database.session_scope() as session:
        event_repo = EventRepository(session)
        for event in until_shutdown(
            await event_repo.lock_held(account_id, received_after=received_after, limit=limit)
        ):
            if event.next_retry_at is not None and event.next_retry_at > utcnow():
                break
            try:
                await _publish_whatsapp(event, str(account_id))
            except ValidationError as exc:  # the stored event itself is unusable: waiting can't fix it
                logger.exception("outbox.held_event_invalid", extra=_event_log_context(event))
                await event_repo.mark_failed(event, error=f"invalid held event: {type(exc).__name__} {REASON_DISCONNECTED}")
            except Exception as exc:  # noqa: BLE001 - broker trouble or no consumer queue yet
                delay = capped_exponential_backoff_seconds(event.publish_attempts + 1)
                await event_repo.schedule_retry(
                    event, error=stored_error_text(exc), next_retry_at=utcnow() + timedelta(seconds=delay)
                )
                logger.warning(
                    "outbox.held_release_paused",
                    extra={**_event_log_context(event), "retry_in_seconds": delay, "exception_type": type(exc).__name__},
                )
                break
            else:
                await event_repo.mark_published(event)
                released += 1
    return released


async def _reduce_whole_payloads() -> int:
    """Take other events' content out of WhatsApp rows stored before each kept only its own part of the webhook."""
    reduced = 0
    while True:
        async with database.session_scope() as session:
            events = await EventRepository(session).lock_whole_webhook_payloads(limit=_REDUCE_BATCH_SIZE)
            for event in events:
                event.payload = own_payload(event)
                event.event_version = WHATSAPP_OWN_PAYLOAD_VERSION
        reduced += len(events)
        if len(events) < _REDUCE_BATCH_SIZE:
            break
    if reduced:
        logger.info("outbox.whole_payloads_reduced", extra={"reduced": reduced})
    return reduced


async def expire_held(*, settings: Settings) -> int:
    """Delete the content of everything that stayed undelivered past the retention period, in small transactions.
    Safe to repeat, to run twice at once and to resume after a failure: each batch is complete in itself."""
    expired = 0
    while True:
        async with database.session_scope() as session:
            count = await EventRepository(session).expire_held(
                received_until=retention_cutoff(settings), limit=_EXPIRY_BATCH_SIZE
            )
        expired += count
        if count < _EXPIRY_BATCH_SIZE:
            break
    if expired:
        logger.info(
            "outbox.held_expired", extra={"expired": expired, "retention_days": settings.whatsapp_held_retention_days}
        )
    await _reduce_whole_payloads()
    return expired


async def _expire_held_forever(settings: Settings) -> None:
    """Its own task: neither a slow clean-up nor its failure may delay the delivery of webhooks."""
    while True:
        try:
            await expire_held(settings=settings)
            delay = _EXPIRY_INTERVAL_SECONDS
        except Exception as exc:  # noqa: BLE001 - database away: try again soon
            logger.error("outbox.held_expiry_failed", extra={"exception_type": type(exc).__name__})
            delay = _EXPIRY_RETRY_SECONDS
        await asyncio.sleep(delay)


async def release_held(*, settings: Settings) -> int:
    """Deliver what was held for numbers that are connected again (WA-3), a bounded batch per number and pass.
    "Connected" is only ever written by whatsapp-service after it checked the credentials with Meta."""
    async with database.session_scope() as session:
        held = await EventRepository(session).summarize_held()
    released = 0
    for phone_number_id, account_id, waiting, _ in until_shutdown(held):
        entry = await read_routing_entry(redis_client, phone_number_id)
        if entry is None or not entry.connected or entry.whatsapp_account_id != str(account_id):
            continue
        count = await _release_held_for(
            account_id,
            # Checked here as well, so an event past its time is not delivered even if `expire_held` is late.
            received_after=retention_cutoff(settings),
            limit=settings.outbox_held_release_batch_size,
        )
        released += count
        logger.info(
            "outbox.held_released",
            extra={"whatsapp_account_id": str(account_id), "released": count, "waiting_before": waiting},
        )
    return released


async def _process_event(event: Event, *, event_repo: EventRepository, settings: Settings) -> None:
    if event.meta_field in WHATSAPP_META_FIELDS:
        await _process_whatsapp_event(event, event_repo=event_repo, settings=settings)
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
        # full traceback via `logger.exception`, not just the error text (which
        # for some exception types is only the missing key/attribute, not
        # where it happened).
        logger.exception(
            "outbox.publish_failed",
            extra={**_event_log_context(event), "attempt": event.publish_attempts + 1, "exception_type": type(exc).__name__},
        )
        await _handle_failure(event, event_repo=event_repo, settings=settings, error=stored_error_text(exc))
        return

    await event_repo.mark_published(event)
    logger.info("outbox.published", extra=_event_log_context(event))


async def run_once(*, settings: Settings | None = None) -> int:
    """Process one batch of due PENDING events. Returns how many were attempted.

    Split out from `run_forever` so tests (and anything else) can drive
    exactly one pass deterministically instead of managing a long-running loop.
    """
    settings = settings or get_settings()

    await release_held(settings=settings)
    async with database.session_scope() as session:
        event_repo = EventRepository(session)
        due_events = await event_repo.list_due(
            limit=settings.outbox_batch_size, whatsapp_received_after=retention_cutoff(settings)
        )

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
    configure_logging(f"{settings.service_name}.outbox-worker", settings.log_level, protect_credentials=True)

    await _connect_with_retry()
    heartbeat_task = asyncio.create_task(run_heartbeat(is_healthy=rabbitmq_client.check_connection))
    expiry_task = asyncio.create_task(_expire_held_forever(settings))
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
        for task in (heartbeat_task, expiry_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
