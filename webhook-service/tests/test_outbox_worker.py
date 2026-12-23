"""End-to-end tests for the outbox worker, against real Postgres, real
Redis (account cache), and real RabbitMQ (actual publish, actually consumed
back to verify the message content) — not mocked.

Deliberately does NOT use the `db_session` rollback fixture other tests use:
the worker opens its own DB session from the shared `database` singleton
(a separate connection), so test data must be genuinely committed to be
visible to it — a savepoint-only "commit" on a borrowed connection would be
invisible outside that connection, and the worker would see zero rows.
Unique fingerprints/comment_ids per test (same pattern as the webhook API
tests) make real commits safe to leave behind.
"""

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import ProcessingStatus
from app.repositories.event_repository import EventRepository
from app.workers import outbox_worker
from sendlo_shared.cache import (
    InstagramAccountCacheEntry,
    WhatsAppAccountCacheEntry,
    instagram_account_cache_key,
    whatsapp_account_cache_key,
)
from sendlo_shared.event_bus import (
    CommentReceivedEvent,
    EventConsumer,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
    WhatsAppMessageReceivedEvent,
    WhatsAppMessageStatusEvent,
)
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

RABBITMQ_URL = get_settings().rabbitmq_url


@pytest_asyncio.fixture(autouse=True)
async def _clean_events_table():
    """The worker processes *all* due PENDING rows table-wide, not just the
    ones a given test created — real commits left by earlier runs of this
    file (or an interrupted run) would otherwise leak into another test's
    `processed_count` assertions. Truncate before every test for a clean slate.
    """
    from sqlalchemy import text

    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM webhook.events"))
    yield
    # `database`'s async engine is also a module-level singleton pooling
    # connections bound to whichever event loop first used them — same
    # cross-test-loop issue as the Redis/RabbitMQ singletons below.
    # Disposing forces the next test's first use to open a fresh connection
    # in *its* loop instead of reusing one from this test's (about to be
    # closed) loop.
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _fresh_worker_connections():
    """`outbox_worker.redis_client`/`outbox_worker.rabbitmq_client` are
    module-level singletons (matching production, where the worker process
    owns one long-lived connection each). pytest-asyncio gives each test
    function its own event loop by default, and a connection's socket is
    bound to the loop that created it — reusing the same singleton
    connection across two different tests' loops fails with "Event loop is
    closed". Rebinding the module attribute to a fresh client per test (and
    tearing it down after) keeps every test's connections in its own loop.
    """
    outbox_worker.redis_client = RedisClient(get_settings().redis_url)
    await outbox_worker.rabbitmq_client.connect()
    yield
    await outbox_worker.rabbitmq_client.close()
    await outbox_worker.redis_client.close()


async def _seed_cache(instagram_user_id: str, *, user_id: str, instagram_account_id: str) -> None:
    entry = InstagramAccountCacheEntry(
        user_id=user_id, instagram_account_id=instagram_account_id, connected=True
    )
    await outbox_worker.redis_client.set_json(
        instagram_account_cache_key(instagram_user_id), entry.model_dump()
    )


async def _seed_whatsapp_cache(
    phone_number_id: str, *, user_id: str, whatsapp_account_id: str, connected: bool = True
) -> None:
    entry = WhatsAppAccountCacheEntry(user_id=user_id, whatsapp_account_id=whatsapp_account_id, connected=connected)
    await outbox_worker.redis_client.set_json(whatsapp_account_cache_key(phone_number_id), entry.model_dump())


async def _create_committed_event(**kwargs) -> str:
    """Returns the comment_id (used to re-fetch the row's latest state after the worker runs)."""
    async with database.session_scope() as session:
        repo = EventRepository(session)
        event = await repo.create_if_not_duplicate(**kwargs)
        assert event is not None
        return event.comment_id


async def _fetch_by_comment_id(comment_id: str):
    async with database.session_scope() as session:
        repo = EventRepository(session)
        return await repo.get_by_comment_id(comment_id)


@pytest.mark.asyncio
async def test_resolved_event_is_published_and_marked_published():
    instagram_user_id = f"ig-user-{uuid.uuid4().hex[:8]}"
    instagram_account_id = str(uuid.uuid4())
    await _seed_cache(
        instagram_user_id, user_id=str(uuid.uuid4()), instagram_account_id=instagram_account_id
    )

    comment_id = f"comment-{uuid.uuid4().hex[:8]}"
    await _create_committed_event(
        meta_field="comments",
        payload={"raw": "payload"},
        payload_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
        instagram_user_id=instagram_user_id,
        comment_id=comment_id,
        media_id="media-1",
        commenter_instagram_id="commenter-1",
        comment_text="link",
    )

    # Bind a real queue to observe what actually gets published.
    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[CommentReceivedEvent] = []

    async def handler(received_event):
        received.append(received_event)

    queue_name = f"test-outbox-observer-{uuid.uuid4().hex[:8]}"
    await consumer.consume(queue_name=queue_name, routing_keys=["comment.received"], handler=handler)

    processed_count = await outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed_count == 1
    assert len(received) == 1
    assert received[0].instagram_account_id == instagram_account_id
    assert received[0].comment_id == comment_id

    event = await _fetch_by_comment_id(comment_id)
    assert event.processing_status == ProcessingStatus.PUBLISHED
    assert event.processed_at is not None

    await rabbitmq_client.close()


@pytest.mark.asyncio
async def test_resolved_message_event_is_published_as_instagram_message_received():
    instagram_user_id = f"ig-user-{uuid.uuid4().hex[:8]}"
    instagram_account_id = str(uuid.uuid4())
    await _seed_cache(
        instagram_user_id, user_id=str(uuid.uuid4()), instagram_account_id=instagram_account_id
    )

    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="messages",
            payload={"raw": "payload"},
            payload_fingerprint=fingerprint,
            instagram_user_id=instagram_user_id,
            sender_instagram_id="sender-1",
            message_text="yes please",
            meta_message_id=f"mid-{uuid.uuid4().hex[:8]}",
        )
        assert event is not None

    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[InstagramMessageReceivedEvent] = []

    async def handler(received_event):
        received.append(received_event)

    queue_name = f"test-outbox-message-observer-{uuid.uuid4().hex[:8]}"
    await consumer.consume(
        queue_name=queue_name, routing_keys=["instagram_message.received"], handler=handler
    )

    processed_count = await outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed_count == 1
    assert len(received) == 1
    assert received[0].instagram_account_id == instagram_account_id
    assert received[0].sender_id == "sender-1"
    assert received[0].text == "yes please"

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PUBLISHED

    await rabbitmq_client.close()


@pytest.mark.asyncio
async def test_resolved_postback_event_is_published_as_instagram_postback_received():
    instagram_user_id = f"ig-user-{uuid.uuid4().hex[:8]}"
    instagram_account_id = str(uuid.uuid4())
    await _seed_cache(
        instagram_user_id, user_id=str(uuid.uuid4()), instagram_account_id=instagram_account_id
    )

    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="messaging_postbacks",
            payload={"raw": "payload"},
            payload_fingerprint=fingerprint,
            instagram_user_id=instagram_user_id,
            sender_instagram_id="sender-1",
            postback_mid=f"mid-{uuid.uuid4().hex[:8]}",
            postback_title="I've Followed You",
            postback_payload="confirm_follow",
        )
        assert event is not None

    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[InstagramPostbackReceivedEvent] = []

    async def handler(received_event):
        received.append(received_event)

    queue_name = f"test-outbox-postback-observer-{uuid.uuid4().hex[:8]}"
    await consumer.consume(
        queue_name=queue_name, routing_keys=["instagram_postback.received"], handler=handler
    )

    processed_count = await outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed_count == 1
    assert len(received) == 1
    assert received[0].instagram_account_id == instagram_account_id
    assert received[0].sender_id == "sender-1"
    assert received[0].payload == "confirm_follow"
    assert received[0].title == "I've Followed You"

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PUBLISHED

    await rabbitmq_client.close()


@pytest.mark.asyncio
async def test_unresolvable_instagram_user_id_is_retried_with_backoff():
    comment_id = f"comment-{uuid.uuid4().hex[:8]}"
    await _create_committed_event(
        meta_field="comments",
        payload={},
        payload_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
        instagram_user_id=f"unregistered-ig-user-{uuid.uuid4().hex[:8]}",
        comment_id=comment_id,
    )

    processed_count = await outbox_worker.run_once(settings=get_settings())
    assert processed_count >= 1

    event = await _fetch_by_comment_id(comment_id)
    assert event.processing_status == ProcessingStatus.PENDING  # not FAILED yet
    assert event.publish_attempts == 1
    assert event.next_retry_at is not None
    assert event.last_error is not None

    # Not due again immediately — backoff must have pushed next_retry_at into the future.
    async with database.session_scope() as session:
        still_due = await EventRepository(session).list_due(limit=1000)
    assert event.id not in {e.id for e in still_due}


@pytest.mark.asyncio
async def test_exhausted_retries_marks_event_failed():
    settings = get_settings().model_copy(update={"outbox_max_publish_attempts": 2})
    comment_id = f"comment-{uuid.uuid4().hex[:8]}"
    await _create_committed_event(
        meta_field="comments",
        payload={},
        payload_fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
        instagram_user_id=f"unregistered-ig-user-{uuid.uuid4().hex[:8]}",
        comment_id=comment_id,
    )

    await outbox_worker.run_once(settings=settings)
    event = await _fetch_by_comment_id(comment_id)
    assert event.processing_status == ProcessingStatus.PENDING

    # Force it due again without waiting for real backoff time to pass.
    async with database.session_scope() as session:
        event_in_session = await EventRepository(session).get_by_comment_id(comment_id)
        event_in_session.next_retry_at = None

    await outbox_worker.run_once(settings=settings)
    event = await _fetch_by_comment_id(comment_id)
    assert event.processing_status == ProcessingStatus.FAILED
    assert event.publish_attempts == 2


@pytest.mark.asyncio
async def test_resolved_whatsapp_message_event_is_published():
    phone_number_id = f"phone-{uuid.uuid4().hex[:8]}"
    whatsapp_account_id = str(uuid.uuid4())
    await _seed_whatsapp_cache(
        phone_number_id, user_id=str(uuid.uuid4()), whatsapp_account_id=whatsapp_account_id
    )

    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_messages",
            payload={"raw": "payload"},
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=phone_number_id,
            whatsapp_contact_wa_id="15559998888",
            whatsapp_contact_name="Jane Doe",
            whatsapp_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
            whatsapp_message_type="text",
            whatsapp_message_text="hi there",
        )
        assert event is not None
    wa_message_id = event.whatsapp_message_id

    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[WhatsAppMessageReceivedEvent] = []

    async def handler(received_event):
        received.append(received_event)

    queue_name = f"test-outbox-whatsapp-observer-{uuid.uuid4().hex[:8]}"
    await consumer.consume(
        queue_name=queue_name, routing_keys=["whatsapp_message.received"], handler=handler
    )

    processed_count = await outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed_count == 1
    assert len(received) == 1
    assert received[0].whatsapp_account_id == whatsapp_account_id
    assert received[0].contact_wa_id == "15559998888"
    assert received[0].contact_name == "Jane Doe"
    assert received[0].wa_message_id == wa_message_id
    assert received[0].message_type == "text"
    assert received[0].text_body == "hi there"

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PUBLISHED

    await rabbitmq_client.close()


@pytest.mark.asyncio
async def test_unresolvable_whatsapp_phone_number_id_is_retried_with_backoff():
    """An unknown phone_number_id (no cache entry at all — e.g. a
    misconfigured webhook subscription, or a race with account connect)
    must be handled the same safe, observable way as an unresolvable
    Instagram account: retried with backoff, never silently dropped, never
    an unhandled exception."""
    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_messages",
            payload={},
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=f"unregistered-phone-{uuid.uuid4().hex[:8]}",
            whatsapp_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
            whatsapp_message_type="text",
            whatsapp_message_text="hi",
        )
        assert event is not None

    processed_count = await outbox_worker.run_once(settings=get_settings())
    assert processed_count >= 1

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PENDING  # not FAILED yet
    assert stored.publish_attempts == 1
    assert stored.next_retry_at is not None
    assert stored.last_error is not None
    assert "phone_number_id" in stored.last_error


@pytest.mark.asyncio
async def test_event_of_a_disconnected_whatsapp_account_is_held():
    """A cache entry that exists but is `connected=False` (the account was
    disconnected): never publish on behalf of a disconnected account, but
    keep the event for its reconnection (WA-3, `test_whatsapp_held_events.py`)."""
    phone_number_id = f"phone-disconnected-{uuid.uuid4().hex[:8]}"
    await _seed_whatsapp_cache(
        phone_number_id, user_id=str(uuid.uuid4()), whatsapp_account_id=str(uuid.uuid4()), connected=False
    )

    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_messages",
            payload={},
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=phone_number_id,
            whatsapp_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
            whatsapp_message_type="text",
            whatsapp_message_text="hi",
        )
        assert event is not None

    await outbox_worker.run_once(settings=get_settings())

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.HELD
    assert stored.publish_attempts == 0


@pytest.mark.asyncio
async def test_resolved_whatsapp_status_event_is_published():
    phone_number_id = f"phone-{uuid.uuid4().hex[:8]}"
    whatsapp_account_id = str(uuid.uuid4())
    await _seed_whatsapp_cache(
        phone_number_id, user_id=str(uuid.uuid4()), whatsapp_account_id=whatsapp_account_id
    )

    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_statuses",
            payload={"raw": "payload"},
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=phone_number_id,
            whatsapp_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
            whatsapp_status="delivered",
        )
        assert event is not None
    wa_message_id = event.whatsapp_message_id

    rabbitmq_client = RabbitMQClient(RABBITMQ_URL)
    await rabbitmq_client.connect()
    consumer = EventConsumer(rabbitmq_client)
    received: list[WhatsAppMessageStatusEvent] = []

    async def handler(received_event):
        received.append(received_event)

    queue_name = f"test-outbox-whatsapp-status-observer-{uuid.uuid4().hex[:8]}"
    await consumer.consume(
        queue_name=queue_name, routing_keys=["whatsapp_message.status_updated"], handler=handler
    )

    processed_count = await outbox_worker.run_once(settings=get_settings())
    await asyncio.sleep(0.5)

    assert processed_count == 1
    assert len(received) == 1
    assert received[0].whatsapp_account_id == whatsapp_account_id
    assert received[0].wa_message_id == wa_message_id
    assert received[0].status == "delivered"

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PUBLISHED

    await rabbitmq_client.close()


@pytest.mark.asyncio
async def test_unresolvable_whatsapp_status_phone_number_id_is_retried_with_backoff():
    fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
    async with database.session_scope() as session:
        event = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_statuses",
            payload={},
            payload_fingerprint=fingerprint,
            whatsapp_phone_number_id=f"unregistered-phone-{uuid.uuid4().hex[:8]}",
            whatsapp_message_id=f"wamid-{uuid.uuid4().hex[:8]}",
            whatsapp_status="sent",
        )
        assert event is not None

    processed_count = await outbox_worker.run_once(settings=get_settings())
    assert processed_count >= 1

    async with database.session_scope() as session:
        stored = await EventRepository(session).get_by_payload_fingerprint(fingerprint)
    assert stored.processing_status == ProcessingStatus.PENDING
    assert stored.publish_attempts == 1
    assert stored.last_error is not None
