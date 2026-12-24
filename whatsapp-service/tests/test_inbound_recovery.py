"""The real worker wiring, end to end against real RabbitMQ and PostgreSQL: retry after a database outage, the
dead-letter queue, and the authorised replay endpoints."""

import asyncio
import contextlib
import json
import uuid
from functools import partial

import aio_pika
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.api.deps import get_inbound_dlq_service
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.services.inbound_dlq_service import InboundDlqService
from app.workers import whatsapp_inbound_consumer as worker
from sendlo_shared.event_bus import EventConsumer
from sendlo_shared.rabbitmq import RabbitMQClient
from sendlo_shared.rabbitmq.retry import ATTEMPT_HEADER, retry_queue_name
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url
from tests.test_whatsapp_inbound_consumer import _event, _make_account

pytestmark = pytest.mark.asyncio
DELAYS = (0.1, 0.2)
HEADERS = {
    "Authorization": f"Bearer {get_settings().admin_service_credential}",
    "X-Admin-Service-Identity": "admin-service",
    "X-Admin-User-Id": "admin-1",
}


@pytest_asyncio.fixture
async def pipeline(monkeypatch, tmp_path):
    """`worker.run_forever()` itself on a private queue, with short delays."""
    queue = f"test-inbound-{uuid.uuid4().hex[:8]}"
    settings = get_settings().model_copy(
        update={"whatsapp_inbound_queue": queue, "whatsapp_inbound_retry_delays_seconds": DELAYS}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(worker, "run_heartbeat", partial(worker.run_heartbeat, path=str(tmp_path / "healthy")))

    side = RabbitMQClient(settings.rabbitmq_url)
    await side.connect()
    tasks = []

    async def start():
        monkeypatch.setattr(worker, "rabbitmq_client", RabbitMQClient(settings.rabbitmq_url))
        monkeypatch.setattr(worker, "event_consumer", EventConsumer(worker.rabbitmq_client))
        monkeypatch.setattr(worker, "redis_client", RedisClient(isolated_redis_url()))
        task = asyncio.create_task(worker.run_forever())
        tasks.append(task)
        await asyncio.sleep(0.5)
        assert not task.done(), task.exception()
        return task

    async def publish(event, body=None):
        await side.channel.default_exchange.publish(
            aio_pika.Message(body or json.dumps(event.model_dump(mode="json")).encode(), correlation_id="webhook-row-1"),
            routing_key=queue,
        )

    async def dlq_depth():
        return (await side.declare_queue(f"{queue}.dlq")).declaration_result.message_count

    app.dependency_overrides[get_inbound_dlq_service] = lambda: InboundDlqService(
        rabbitmq_url=settings.rabbitmq_url, queue_name=queue
    )
    side.start, side.send, side.dlq_depth, side.queue_name = start, publish, dlq_depth, queue
    yield side

    app.dependency_overrides.pop(get_inbound_dlq_service, None)
    for task in tasks:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    for name in (queue, f"{queue}.dlq", *(retry_queue_name(queue, d) for d in DELAYS)):
        await side.channel.queue_delete(name)
    await side.close()
    await database.dispose()


@pytest_asyncio.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _stored(wamid):
    async with database.session_scope() as session:
        return await ConversationMessageRepository(session).get_by_wa_message_id(wamid)


async def _wait_for(check, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not (result := await check()):
            await asyncio.sleep(0.05)
    return result


def _break_database(monkeypatch, *, failures):
    """The first `failures` message transactions fail like a lost connection."""
    real = worker.handle_whatsapp_message_received
    calls = {"n": 0}

    async def flaky(event):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise OperationalError("INSERT", {}, ConnectionResetError())
        await real(event)

    monkeypatch.setattr(worker, "handle_whatsapp_message_received", flaky)
    return calls


def _new_event(account_id):
    return _event(whatsapp_account_id=str(account_id), wa_message_id=f"wamid-{uuid.uuid4().hex}")


async def test_message_survives_a_temporary_database_outage(pipeline, monkeypatch):
    calls = _break_database(monkeypatch, failures=2)
    await pipeline.start()
    event = _new_event(await _make_account())
    await pipeline.send(event)

    await _wait_for(lambda: _stored(event.wa_message_id))
    assert calls["n"] == 3
    assert await pipeline.dlq_depth() == 0


async def test_message_is_stored_while_redis_is_down(pipeline, monkeypatch):
    await pipeline.start()
    monkeypatch.setattr(worker, "redis_client", RedisClient("redis://127.0.0.1:1/0"))
    event = _new_event(await _make_account())
    await pipeline.send(event)
    await _wait_for(lambda: _stored(event.wa_message_id))


async def test_long_outage_dead_letters_and_authorised_replay_recovers(pipeline, monkeypatch, api):
    calls = _break_database(monkeypatch, failures=3)
    await pipeline.start()
    event = _new_event(await _make_account())
    await pipeline.send(event)
    await _wait_for(pipeline.dlq_depth)
    assert calls["n"] == 3 and await _stored(event.wa_message_id) is None

    listing = await api.get("/api/v1/internal/whatsapp-inbound-dlq", headers=HEADERS)
    assert listing.status_code == 200
    [item] = listing.json()["data"]["messages"]
    assert item["event_id"] == event.event_id
    assert item["webhook_event_id"] == "webhook-row-1"
    assert (item["failed_attempts"], item["last_retried_error"]) == (3, "OperationalError")
    for private in (event.text_body, event.contact_wa_id, event.wa_message_id, event.contact_name):
        assert private not in listing.text

    dry = await api.post("/api/v1/internal/whatsapp-inbound-dlq/replay", headers=HEADERS, json={})
    assert dry.json()["data"]["replayed"] == 0 and len(dry.json()["data"]["messages"]) == 1
    assert await _wait_for(pipeline.dlq_depth) == 1

    done = await api.post(
        "/api/v1/internal/whatsapp-inbound-dlq/replay", headers=HEADERS,
        json={"dry_run": False, "event_ids": [event.event_id, "missing"]},
    )
    assert done.json()["data"]["replayed"] == 1
    assert done.json()["data"]["not_found"] == ["missing"]
    await _wait_for(lambda: _stored(event.wa_message_id))
    assert await pipeline.dlq_depth() == 0


async def test_malformed_message_is_kept_not_retried_and_never_replayed(pipeline, api):
    await pipeline.start()
    await pipeline.send(None, body=b"not json")
    await _wait_for(pipeline.dlq_depth)
    result = await api.post("/api/v1/internal/whatsapp-inbound-dlq/replay", headers=HEADERS, json={"dry_run": False})
    assert result.json()["data"]["replayed"] == 0
    assert await _wait_for(pipeline.dlq_depth) == 1


async def test_replaying_an_already_stored_message_changes_nothing(pipeline, api):
    await pipeline.start()
    event = _new_event(await _make_account())
    await pipeline.send(event)
    first = await _wait_for(lambda: _stored(event.wa_message_id))
    await pipeline.channel.default_exchange.publish(
        aio_pika.Message(json.dumps(event.model_dump(mode="json")).encode(), headers={ATTEMPT_HEADER: 2}),
        routing_key=f"{pipeline.queue_name}.dlq",
    )
    await _wait_for(pipeline.dlq_depth)
    await api.post("/api/v1/internal/whatsapp-inbound-dlq/replay", headers=HEADERS, json={"dry_run": False})
    await asyncio.sleep(0.4)
    assert await pipeline.dlq_depth() == 0
    async with database.session_scope() as session:
        rows = await ConversationMessageRepository(session).list_for_conversation(first.conversation_id)
    assert [row.id for row in rows] == [first.id]


async def test_replay_without_a_consumer_queue_keeps_the_message(pipeline, api):
    dlq = f"{pipeline.queue_name}.dlq"
    await pipeline.declare_queue(dlq)
    await pipeline.channel.default_exchange.publish(
        aio_pika.Message(json.dumps({"event_id": "e-1"}).encode()), routing_key=dlq
    )
    response = await api.post("/api/v1/internal/whatsapp-inbound-dlq/replay", headers=HEADERS, json={"dry_run": False})
    assert response.status_code == 409
    assert await _wait_for(pipeline.dlq_depth) == 1


@pytest.mark.parametrize("headers", [{}, {**HEADERS, "Authorization": "Bearer wrong"},
                                     {"Authorization": HEADERS["Authorization"]}])
async def test_dlq_endpoints_need_the_admin_credential(api, headers):
    assert (await api.get("/api/v1/internal/whatsapp-inbound-dlq", headers=headers)).status_code == 401
    replay = await api.post("/api/v1/internal/whatsapp-inbound-dlq/replay", headers=headers, json={"dry_run": False})
    assert replay.status_code == 401


async def test_broker_outage_is_a_clean_502(api):
    app.dependency_overrides[get_inbound_dlq_service] = lambda: InboundDlqService(
        rabbitmq_url="amqp://user:hidden-password@127.0.0.1:1/", queue_name="x"
    )
    try:
        response = await api.get("/api/v1/internal/whatsapp-inbound-dlq", headers=HEADERS)
    finally:
        app.dependency_overrides.pop(get_inbound_dlq_service)
    assert response.status_code == 502
    assert "hidden-password" not in response.text


@pytest.mark.parametrize("number", [None, ""], ids=["new event", "event from before WA5-1a"])
async def test_message_without_any_identity_goes_to_the_dlq_and_the_next_one_is_stored(pipeline, api, number):
    """A message with neither a user id nor a phone number can't be assigned to a customer, so it is not stored or retried."""
    await pipeline.start()
    account_id = await _make_account()
    lost = _new_event(account_id).model_copy(update={"contact_wa_id": number})
    await pipeline.send(lost)
    good = _new_event(account_id).model_copy(update={"contact_wa_id": number, "contact_user_id": "US.1234567890"})
    await pipeline.send(good)

    await _wait_for(lambda: _stored(good.wa_message_id))
    await _wait_for(pipeline.dlq_depth)
    assert await pipeline.dlq_depth() == 1 and await _stored(lost.wa_message_id) is None
    [item] = (await api.get("/api/v1/internal/whatsapp-inbound-dlq", headers=HEADERS)).json()["data"]["messages"]
    assert item["event_id"] == lost.event_id
