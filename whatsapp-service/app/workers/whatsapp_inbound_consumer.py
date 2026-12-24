"""Consumes `WhatsAppMessageReceivedEvent` and `WhatsAppMessageStatusEvent`
from RabbitMQ — the other half of the webhook-service -> outbox -> RabbitMQ
pipeline (that side resolves the account and publishes; this side is where
the message actually lands in Sendlo's own database, and where a later
delivery/read/failure status gets applied to it).

Both event types are consumed on one queue (same "one consumer, dispatch by
isinstance" shape as instagram-service's `workflow_interaction_consumer.py`,
which binds `InstagramMessageReceivedEvent`/`InstagramPostbackReceivedEvent`
the same way) rather than two separate worker processes — both mutate the
same `conversation_messages` table, so splitting them would be artificial.

Runs as its own process (see `__main__` below / the
`whatsapp-inbound-consumer` service in docker-compose), separate from the
API process — same reasoning as every other consumer in this codebase: a
slow/misbehaving DB write here must never affect anything else.

A message that fails because the database or Redis is unavailable is retried
with growing delays; any other failure, and the last retry, goes to the
dead-letter queue, which `/internal/whatsapp-inbound-dlq` can inspect and
replay (WA-2, audit I-2).
"""

import asyncio
import contextlib
import weakref

from app.core.config import get_settings
from app.core.rabbitmq import event_consumer, rabbitmq_client
from app.core.redis import redis_client
from app.db.session import database
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.services.account_cache import reconcile_account_cache
from app.services.conversation_service import ConversationService
from app.services.readiness import INBOUND_CONSUMER, reporting_health
from app.services.transient_errors import is_transient_error
from sendlo_shared.event_bus import BaseEvent, WhatsAppMessageReceivedEvent, WhatsAppMessageStatusEvent
from sendlo_shared.health import run_heartbeat
from sendlo_shared.logging import configure_logging, get_logger
from sendlo_shared.rabbitmq import (
    RetryPolicy,
    dead_letter_queue_arguments,
    declare_dead_letter_queue,
    get_dead_letter_queue_depth,
)
from sendlo_shared.worker_shutdown import run_worker, serve_until_shutdown

logger = get_logger("whatsapp-service.whatsapp_inbound_consumer")

DEAD_LETTER_ROUTING_KEY = "whatsapp_message.received.dead"

# An entry disappears by itself once no message of that conversation is being handled.
_conversation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _make_service(session) -> ConversationService:
    return ConversationService(
        session=session,
        accounts_repo=WhatsAppAccountRepository(session),
        conversations_repo=ConversationRepository(session),
        messages_repo=ConversationMessageRepository(session),
        redis_client=redis_client,
    )


async def handle_whatsapp_message_received(event: BaseEvent) -> None:
    assert isinstance(event, WhatsAppMessageReceivedEvent)

    # RabbitMQ hands over up to 10 messages at a time. One conversation's are stored one after the other, in the order
    # they were published, so a backlog delivered after a reconnection does not show up shuffled (WA-3).
    key = f"{event.whatsapp_account_id}:{event.contact_user_id or event.contact_wa_id}"
    lock = _conversation_locks.get(key)
    if lock is None:
        lock = _conversation_locks[key] = asyncio.Lock()
    async with lock, database.session_scope() as session:
        await _make_service(session).record_inbound_message(event)


async def handle_whatsapp_message_status_updated(event: BaseEvent) -> None:
    assert isinstance(event, WhatsAppMessageStatusEvent)

    async with database.session_scope() as session:
        await _make_service(session).apply_status_update(event)


async def _dispatch(event: BaseEvent) -> None:
    """Bound to both routing keys on one queue — `EventConsumer` has
    already resolved `event` to its concrete class via `EVENT_REGISTRY`
    before calling this, so dispatch is a plain isinstance check.
    """
    if isinstance(event, WhatsAppMessageReceivedEvent):
        await handle_whatsapp_message_received(event)
    elif isinstance(event, WhatsAppMessageStatusEvent):
        await handle_whatsapp_message_status_updated(event)


async def _log_whatsapp_inbound_dlq_depth(settings) -> None:
    depth = await get_dead_letter_queue_depth(rabbitmq_client, queue_name=settings.whatsapp_inbound_queue)
    queue = f"{settings.whatsapp_inbound_queue}.dlq"
    if depth:
        logger.warning("dlq.depth", extra={"queue": queue, "message_count": depth})
    else:
        logger.info("dlq.depth", extra={"queue": queue, "message_count": depth})


async def _reconcile_account_cache_forever(interval_seconds: float) -> None:
    """Keeps webhook-service able to route messages after Redis lost data — see `app/services/account_cache.py`."""
    while True:
        try:
            await reconcile_account_cache(database, redis_client)
        except Exception as exc:  # noqa: BLE001 - database or Redis away: try again next time
            logger.warning(
                "whatsapp_inbound_consumer.cache_reconcile_failed", extra={"exception_type": type(exc).__name__}
            )
        await asyncio.sleep(interval_seconds)


async def run_forever() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}.whatsapp-inbound-consumer", settings.log_level, protect_credentials=True)

    await rabbitmq_client.connect()
    await declare_dead_letter_queue(
        rabbitmq_client, queue_name=settings.whatsapp_inbound_queue, routing_key=DEAD_LETTER_ROUTING_KEY
    )

    logger.info("whatsapp_inbound_consumer.started", extra={"queue": settings.whatsapp_inbound_queue})
    heartbeat_task = asyncio.create_task(
        run_heartbeat(
            is_healthy=reporting_health(INBOUND_CONSUMER, rabbitmq_client.check_connection, redis_client),
            dlq_check=lambda: _log_whatsapp_inbound_dlq_depth(settings),
        )
    )
    reconcile_task = asyncio.create_task(
        _reconcile_account_cache_forever(settings.whatsapp_account_cache_reconcile_interval_seconds)
    )
    try:
        await event_consumer.consume(
            queue_name=settings.whatsapp_inbound_queue,
            routing_keys=["whatsapp_message.received", "whatsapp_message.status_updated"],
            handler=_dispatch,
            queue_arguments=dead_letter_queue_arguments(dead_letter_routing_key=DEAD_LETTER_ROUTING_KEY),
            retry_policy=RetryPolicy(
                delays_seconds=settings.whatsapp_inbound_retry_delays_seconds, is_transient=is_transient_error
            ),
        )
        # `consume()` registers the callback and returns immediately (aio-pika
        # delivers messages via the connection's own I/O loop) — keep the
        # process alive for as long as the connection is.
        await serve_until_shutdown(rabbitmq_client)
    finally:
        for task in (heartbeat_task, reconcile_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await rabbitmq_client.close()
        await redis_client.close()
        await database.dispose()


if __name__ == "__main__":
    run_worker(run_forever)
