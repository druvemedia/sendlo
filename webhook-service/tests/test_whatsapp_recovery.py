"""Recovery of WhatsApp events after the Redis routing entry was lost: worker behaviour while it is missing, and the
authorised requeue of events that already ended FAILED. Real PostgreSQL, Redis and RabbitMQ."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import aio_pika
import pytest
import pytest_asyncio
import redis.exceptions
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api import deps
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.enums import ProcessingStatus
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.workers import outbox_worker
from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.redis import RedisClient

pytestmark = pytest.mark.asyncio
URL = "/api/v1/internal/events/whatsapp/requeue"
HEADERS = {
    "Authorization": f"Bearer {get_settings().admin_service_credential}",
    "X-Admin-Service-Identity": "admin-service",
    "X-Admin-User-Id": "admin-1",
}


@pytest_asyncio.fixture(autouse=True)
async def _environment(monkeypatch):
    async with database.session_scope() as session:
        await session.execute(text("DELETE FROM webhook.events"))
    cache = RedisClient(get_settings().redis_url)
    broker = RabbitMQClient(get_settings().rabbitmq_url)
    await broker.connect()
    monkeypatch.setattr(outbox_worker, "redis_client", cache)
    monkeypatch.setattr(deps, "redis_client", cache)
    monkeypatch.setattr(outbox_worker, "event_publisher", EventPublisher(broker, exchange_name=f"t-{uuid.uuid4().hex}"))
    yield
    await broker.channel.exchange_delete(outbox_worker.event_publisher._exchange_name)
    await broker.close()
    await cache.close()
    await database.dispose()


@pytest_asyncio.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _consumer_queue():
    """Stands in for whatsapp-inbound-consumer having declared its queue."""
    channel = outbox_worker.event_publisher._client.channel
    exchange = await channel.declare_exchange(
        outbox_worker.event_publisher._exchange_name, aio_pika.ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(exclusive=True)
    for key in ("whatsapp_message.received", "whatsapp_message.status_updated"):
        await queue.bind(exchange, key)
    return queue


def _number() -> str:
    return f"pn-{uuid.uuid4().hex[:10]}"


async def _route(number: str, *, connected=True):
    entry = WhatsAppAccountCacheEntry(
        user_id=str(uuid.uuid4()), whatsapp_account_id=str(uuid.uuid4()), connected=connected
    )
    await outbox_worker.redis_client.set_json(whatsapp_account_cache_key(number), entry.model_dump())


async def _add(number: str | None, *, status=ProcessingStatus.PENDING, field="whatsapp_messages", **extra) -> uuid.UUID:
    async with database.session_scope() as session:
        event = Event(
            meta_field=field, payload_fingerprint=uuid.uuid4().hex, processing_status=status,
            whatsapp_phone_number_id=number, whatsapp_message_type="text", whatsapp_message_text="private text",
            whatsapp_status="delivered" if field == "whatsapp_statuses" else None,
            **{"payload": {}, "whatsapp_message_id": f"wamid-{uuid.uuid4().hex}",
               "whatsapp_contact_wa_id": "15550001111", **extra},
        )
        session.add(event)
        await session.flush()
        return event.id


async def _get(event_id) -> Event:
    async with database.session_scope() as session:
        return await session.get(Event, event_id)


async def _make_due(event_id):
    async with database.session_scope() as session:
        (await session.get(Event, event_id)).next_retry_at = None


async def test_event_waits_for_a_missing_entry_and_is_delivered_once_it_is_rebuilt():
    queue, number = await _consumer_queue(), _number()
    event_id = await _add(number)
    await outbox_worker.run_once()
    waiting = await _get(event_id)
    assert waiting.processing_status == ProcessingStatus.PENDING
    assert waiting.last_error.endswith("(no routing entry)")

    await _route(number)
    await _make_due(event_id)
    await outbox_worker.run_once()
    assert (await _get(event_id)).processing_status == ProcessingStatus.PUBLISHED
    assert await queue.get(no_ack=True) is not None


async def test_disconnected_number_is_told_apart_from_a_missing_entry():
    number = _number()
    await _route(number, connected=False)
    event_id = await _add(number)
    await outbox_worker.run_once()
    assert (await _get(event_id)).last_error.endswith("(account disconnected)")


@pytest.mark.parametrize("value", ["{not json", "[]", '{"user_id": "only"}'])
async def test_unreadable_entry_only_delays_its_own_event(value):
    """It used to raise out of the whole pass, blocking every other event, Instagram's included."""
    queue, bad, good = await _consumer_queue(), _number(), _number()
    await outbox_worker.redis_client.client.set(whatsapp_account_cache_key(bad), value)
    await _route(good)
    bad_id, good_id = await _add(bad), await _add(good)
    await outbox_worker.run_once()
    assert (await _get(bad_id)).processing_status == ProcessingStatus.PENDING
    assert (await _get(good_id)).processing_status == ProcessingStatus.PUBLISHED
    assert await queue.get(no_ack=True) is not None


async def test_redis_outage_costs_no_attempt(monkeypatch):
    event_id = await _add(_number())
    monkeypatch.setattr(outbox_worker, "redis_client", RedisClient("redis://127.0.0.1:1/0"))

    async def down(key):
        raise redis.exceptions.ConnectionError("down")

    monkeypatch.setattr(outbox_worker.redis_client, "get_json", down)
    with pytest.raises(redis.exceptions.ConnectionError):  # `run_pass_safely` logs this and backs off
        await outbox_worker.run_once()
    event = await _get(event_id)
    assert (event.processing_status, event.publish_attempts) == (ProcessingStatus.PENDING, 0)


@pytest.mark.parametrize("field", ["whatsapp_messages", "whatsapp_statuses"])
async def test_event_is_not_marked_published_when_no_consumer_queue_exists(field):
    number = _number()
    await _route(number)
    event_id = await _add(number, field=field)
    await outbox_worker.run_once()
    event = await _get(event_id)
    assert event.processing_status == ProcessingStatus.PENDING
    assert "No queue is bound" in event.last_error


async def test_requeue_recovers_only_failed_routable_whatsapp_events(api):
    queue = await _consumer_queue()
    good, unroutable = _number(), _number()
    await _route(good)
    failed = {"status": ProcessingStatus.FAILED, "publish_attempts": 8}
    message, status = await _add(good, **failed), await _add(good, field="whatsapp_statuses", **failed)
    still_broken = await _add(unroutable, **failed)
    published = await _add(good, status=ProcessingStatus.PUBLISHED)
    instagram = await _add(good, field="comments", **failed)
    disconnected = await _add(good, last_error="No connected … (account disconnected)", **failed)

    dry = await api.post(URL, headers=HEADERS, json={})
    assert dry.status_code == 200
    assert dry.json()["data"] == {
        "failed": 3, "failed_not_routable": 1, "requeued": 0, "event_ids": [str(message), str(status)],
    }
    assert (await _get(message)).processing_status == ProcessingStatus.FAILED
    assert "private text" not in dry.text and "15550001111" not in dry.text

    done = await api.post(URL, headers=HEADERS, json={"dry_run": False})
    assert done.json()["data"]["requeued"] == 2
    await database.dispose()
    row = await _get(message)
    assert (row.processing_status, row.publish_attempts, row.next_retry_at) == (ProcessingStatus.PENDING, 0, None)
    for untouched in (still_broken, instagram, disconnected):
        assert (await _get(untouched)).processing_status == ProcessingStatus.FAILED
    assert (await _get(published)).processing_status == ProcessingStatus.PUBLISHED

    await outbox_worker.run_once()
    assert (await _get(message)).processing_status == ProcessingStatus.PUBLISHED
    assert await queue.get(no_ack=True) is not None

    again = await api.post(URL, headers=HEADERS, json={"dry_run": False})
    assert again.json()["data"]["requeued"] == 0


async def test_requeue_filters_limit_and_explicit_disconnected(api):
    number, other = _number(), _number()
    await _route(number)
    await _route(other)
    now = datetime.now(timezone.utc)
    old = await _add(number, status=ProcessingStatus.FAILED, created_at=now - timedelta(days=3))
    new = await _add(number, status=ProcessingStatus.FAILED)
    kept_out = await _add(number, status=ProcessingStatus.FAILED, last_error="x (account disconnected)")
    await _add(other, status=ProcessingStatus.FAILED)

    async def ids(**body):
        body = {"phone_number_ids": [number], **body}
        return (await api.post(URL, headers=HEADERS, json=body)).json()["data"]["event_ids"]

    assert await ids() == [str(old), str(new)]
    assert await ids(limit=1) == [str(old)]
    assert await ids(created_from=(now - timedelta(days=1)).isoformat()) == [str(new)]
    assert await ids(created_to=(now - timedelta(days=1)).isoformat()) == [str(old)]
    assert set(await ids(include_disconnected=True)) == {str(old), str(new), str(kept_out)}


async def test_two_requeues_at_once_never_take_the_same_event():
    number = _number()
    await _add(number, status=ProcessingStatus.FAILED)
    filters = dict(phone_number_ids=[number], created_from=None, created_to=None, include_disconnected=False, limit=10,
                   received_after=datetime.now(timezone.utc) - timedelta(days=90))
    async with database.session_scope() as first, database.session_scope() as second:
        assert len(await EventRepository(first).lock_failed_whatsapp(**filters)) == 1
        assert await EventRepository(second).lock_failed_whatsapp(**filters) == []


@pytest.mark.parametrize(
    "headers", [{}, {**HEADERS, "Authorization": "Bearer wrong"}, {"Authorization": HEADERS["Authorization"]}]
)
async def test_requeue_needs_the_admin_credential(api, headers):
    assert (await api.post(URL, headers=headers, json={"dry_run": False})).status_code == 401


async def test_requeue_rejects_unknown_and_out_of_range_input(api):
    for body in ({"phone": "x"}, {"limit": 0}, {"limit": 501}, {"phone_number_ids": []}):
        assert (await api.post(URL, headers=HEADERS, json=body)).status_code == 422


def _stored_without_a_number(user_id: str | None) -> dict:
    """The columns and payload of a message stored before WA5-1a: the user id is only in the payload."""
    message = {"id": f"wamid-{uuid.uuid4().hex}", "type": "text", "text": {"body": "private text"}}
    if user_id:
        message["from_user_id"] = user_id
    change = {"field": "messages", "value": {"messages": [message]}}
    return {
        "payload": {"entry": [{"id": "waba", "changes": [change]}]},
        "whatsapp_message_id": message["id"], "whatsapp_contact_wa_id": None,
    }


async def test_user_id_reaches_the_event_without_a_number():
    queue, number = await _consumer_queue(), _number()
    await _route(number)
    for user_id in ("US.1", None):
        await _add(number, **_stored_without_a_number(user_id))
        await outbox_worker.run_once()
        published = json.loads((await queue.get()).body)
        assert (published["contact_user_id"], published["contact_wa_id"]) == (user_id, None)


async def test_a_held_message_is_released_with_its_user_id():
    queue, number = await _consumer_queue(), _number()
    await _route(number, connected=False)
    event_id = await _add(number, **_stored_without_a_number("US.1"))
    await outbox_worker.run_once()
    held = await _get(event_id)
    assert held.processing_status == ProcessingStatus.HELD

    await outbox_worker.redis_client.set_json(
        whatsapp_account_cache_key(number),
        WhatsAppAccountCacheEntry(
            user_id=str(uuid.uuid4()), whatsapp_account_id=str(held.held_for_account_id), connected=True
        ).model_dump(),
    )
    await outbox_worker.release_held(settings=get_settings())
    assert json.loads((await queue.get()).body)["contact_user_id"] == "US.1"
