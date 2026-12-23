"""WA-3: messages received while a number is disconnected are kept and delivered, in order, once the same account is
connected again. Real PostgreSQL, Redis and RabbitMQ."""

import asyncio
import json
import signal
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import ProcessingStatus
from app.workers import outbox_worker
from sendlo_shared.cache import WhatsAppAccountCacheEntry, whatsapp_account_cache_key
from sendlo_shared.worker_shutdown import _supervise, shutdown_requested
from tests.test_whatsapp_recovery import (  # noqa: F401 - fixtures
    HEADERS,
    _add,
    _consumer_queue,
    _environment,
    _get,
    _number,
    api,
)

pytestmark = pytest.mark.asyncio
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


async def _set_route(number: str, account_id: uuid.UUID, *, connected: bool) -> None:
    entry = WhatsAppAccountCacheEntry(
        user_id=str(uuid.uuid4()), whatsapp_account_id=str(account_id), connected=connected
    )
    await outbox_worker.redis_client.set_json(whatsapp_account_cache_key(number), entry.model_dump())


async def _drain(queue) -> list[dict]:
    bodies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        bodies.append(json.loads(message.body))
    return bodies


async def _held_number():
    number, account_id = _number(), uuid.uuid4()
    await _set_route(number, account_id, connected=False)
    return number, account_id


async def test_message_for_a_disconnected_number_is_held_without_using_up_attempts():
    number, account_id = await _held_number()
    event_id = await _add(number)
    for _ in range(get_settings().outbox_max_publish_attempts + 2):
        await outbox_worker.run_once()

    event = await _get(event_id)
    assert event.processing_status == ProcessingStatus.HELD
    assert event.held_for_account_id == account_id
    assert (event.publish_attempts, event.next_retry_at) == (0, None)


async def test_reconnection_delivers_held_messages_in_the_order_they_were_sent():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    # They arrive out of order: Meta retries deliveries.
    ids = {
        minutes: await _add(number, whatsapp_message_timestamp=T0 + timedelta(minutes=minutes)) for minutes in (3, 1, 2)
    }
    await outbox_worker.run_once()
    assert await _drain(queue) == []

    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()

    delivered = await _drain(queue)
    assert [d["correlation_id"] for d in delivered] == [str(ids[m]) for m in (1, 2, 3)]
    assert {d["whatsapp_account_id"] for d in delivered} == {str(account_id)}
    for event_id in ids.values():
        event = await _get(event_id)
        assert (event.processing_status, event.held_for_account_id) == (ProcessingStatus.PUBLISHED, None)


async def test_release_is_limited_per_pass_and_new_messages_wait_behind_the_old_ones(monkeypatch):
    monkeypatch.setattr(get_settings(), "outbox_held_release_batch_size", 2)
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    old = [await _add(number, whatsapp_message_timestamp=T0 + timedelta(minutes=i)) for i in range(3)]
    await outbox_worker.run_once()

    await _set_route(number, account_id, connected=True)
    new = await _add(number, whatsapp_message_timestamp=T0 + timedelta(hours=1))
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(i) for i in old[:2]]
    assert (await _get(new)).processing_status == ProcessingStatus.HELD

    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(old[2]), str(new)]


async def test_each_held_message_is_published_once_even_with_two_workers_and_a_second_reconnection():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    for i in range(6):
        await _add(number, whatsapp_message_timestamp=T0 + timedelta(minutes=i))
    await outbox_worker.run_once()
    await _set_route(number, account_id, connected=True)

    settings = get_settings()
    released = await asyncio.gather(
        outbox_worker.release_held(settings=settings), outbox_worker.release_held(settings=settings)
    )
    await _set_route(number, account_id, connected=False)
    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()

    assert sum(released) == 6
    delivered = [d["wa_message_id"] for d in await _drain(queue)]
    assert len(delivered) == len(set(delivered)) == 6


async def test_nothing_is_lost_or_reordered_while_the_consumer_queue_does_not_exist():
    number, account_id = await _held_number()
    ids = [await _add(number, whatsapp_message_timestamp=T0 + timedelta(minutes=i)) for i in range(2)]
    await outbox_worker.run_once()
    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()  # nobody listens: RabbitMQ returns the message

    first, second = [await _get(i) for i in ids]
    assert (first.processing_status, second.processing_status) == (ProcessingStatus.HELD, ProcessingStatus.HELD)
    assert first.next_retry_at is not None and second.next_retry_at is None

    queue = await _consumer_queue()
    await outbox_worker.run_once()
    assert await _drain(queue) == []  # the first one is not due yet and the second must not overtake it
    async with database.session_scope() as session:
        await session.execute(text("UPDATE webhook.events SET next_retry_at = NULL"))
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(i) for i in ids]


@pytest.mark.parametrize(("hangs", "grace_seconds"), [(False, 10), (True, 0.3)])
async def test_a_stop_during_the_release_loses_nothing_and_keeps_the_order(monkeypatch, hangs, grace_seconds):
    """The stop arrives while the second message is published. That one is finished and no other is started, for no
    number. `hangs`: RabbitMQ doesn't answer, so the grace period cuts it off and the batch is released again."""
    queue = await _consumer_queue()
    numbers = [await _held_number() for _ in range(2)]
    ids = [
        [await _add(number, whatsapp_message_timestamp=T0 + timedelta(minutes=i)) for i in range(3)]
        for number, _ in numbers
    ]
    await outbox_worker.run_once()
    for number, account_id in numbers:
        await _set_route(number, account_id, connected=True)
    publish, calls = outbox_worker.event_publisher.publish, []

    async def stop_at_the_second(event, **kwargs):
        calls.append(event.correlation_id)
        if len(calls) == 2:
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(3600 if hangs else 0.2)
        await publish(event, **kwargs)

    async def main():  # as in `run_forever`
        while not shutdown_requested():
            await outbox_worker.run_once()

    with monkeypatch.context() as patched:
        patched.setattr(outbox_worker.event_publisher, "publish", stop_at_the_second)
        async with asyncio.timeout(20):
            cut_off = await _supervise(main, grace_seconds=grace_seconds, signalled=threading.Event())

    assert cut_off is hangs
    assert len(calls) == 2
    first = next(group for group in ids if str(group[0]) == calls[0])
    done = 0 if hangs else 2
    statuses = [(await _get(event_id)).processing_status for event_id in first]
    assert statuses == [ProcessingStatus.PUBLISHED] * done + [ProcessingStatus.HELD] * (3 - done)

    await outbox_worker.run_once()  # the restarted worker
    delivered = [d["correlation_id"] for d in await _drain(queue)]
    for group in ids:
        own = [i for i in delivered if i in {str(event_id) for event_id in group}]
        assert list(dict.fromkeys(own)) == [str(event_id) for event_id in group]
        assert own[-3:] == [str(event_id) for event_id in group]
    assert len(delivered) == (7 if hangs else 6)  # whatsapp-service stores a repeated message once


async def test_another_account_with_the_same_number_never_gets_the_held_messages():
    queue = await _consumer_queue()
    number, _ = await _held_number()
    held = await _add(number)
    await outbox_worker.run_once()

    await _set_route(number, uuid.uuid4(), connected=True)
    fresh = await _add(number)
    await outbox_worker.run_once()

    assert [d["correlation_id"] for d in await _drain(queue)] == [str(fresh)]
    assert (await _get(held)).processing_status == ProcessingStatus.HELD


async def test_a_disconnected_number_does_not_delay_other_numbers():
    queue = await _consumer_queue()
    number, _ = await _held_number()
    other = _number()
    await _set_route(other, uuid.uuid4(), connected=True)
    await _add(number)
    delivered = await _add(other)
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(delivered)]


async def test_delivery_statuses_are_held_and_released_too():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    status_id = await _add(number, field="whatsapp_statuses", whatsapp_status_timestamp=T0)
    await outbox_worker.run_once()
    assert (await _get(status_id)).processing_status == ProcessingStatus.HELD
    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()
    assert (await _drain(queue))[0]["status"] == "delivered"


async def test_held_events_survive_losing_redis():
    number, account_id = await _held_number()
    event_id = await _add(number)
    await outbox_worker.run_once()
    await outbox_worker.redis_client.delete(whatsapp_account_cache_key(number))
    await outbox_worker.run_once()
    assert (await _get(event_id)).processing_status == ProcessingStatus.HELD


async def test_held_overview_needs_the_admin_credential_and_shows_no_content(api):  # noqa: F811
    number, account_id = await _held_number()
    await _add(number)
    await outbox_worker.run_once()
    url = "/api/v1/internal/events/whatsapp/held"
    assert (await api.get(url)).status_code == 401
    response = await api.get(url, headers=HEADERS)
    assert [(r["phone_number_id"], r["whatsapp_account_id"], r["held"]) for r in response.json()["data"]] == [
        (number, str(account_id), 1)
    ]
    assert "private text" not in response.text and "15550001111" not in response.text
