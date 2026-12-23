"""WA-3 retention: the content of what stays undelivered is deleted 90 days after it was received."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from app.core.config import Settings, get_settings
from app.db.session import database
from app.models.enums import ProcessingStatus
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.workers import outbox_worker
from sendlo_shared.utils import utcnow
from tests.test_whatsapp_held_events import _drain, _held_number, _set_route
from tests.test_whatsapp_recovery import (  # noqa: F401 - fixtures
    HEADERS,
    URL,
    _add,
    _consumer_queue,
    _environment,
    _get,
    _number,
    api,
)

pytestmark = pytest.mark.asyncio
OVER, UNDER = timedelta(days=90, minutes=1), timedelta(days=89, hours=23)


async def _received(event_id: uuid.UUID, ago: timedelta) -> uuid.UUID:
    async with database.session_scope() as session:
        (await session.get(Event, event_id)).created_at = utcnow() - ago
    return event_id


async def _hold(number: str, ago: timedelta, **extra) -> uuid.UUID:
    event_id = await _add(number, **extra)
    await outbox_worker.run_once()
    assert (await _get(event_id)).processing_status == ProcessingStatus.HELD
    return await _received(event_id, ago)


async def _expire() -> int:
    return await outbox_worker.expire_held(settings=get_settings())


async def _raw_row(event_id: uuid.UUID) -> str:
    async with database.session_scope() as session:
        return await session.scalar(text("SELECT row_to_json(e)::text FROM webhook.events e WHERE id = :id"), {"id": event_id})


async def test_after_90_days_the_content_is_gone_and_a_minimal_record_stays():
    number, account_id = await _held_number()
    event_id = await _hold(number, OVER, whatsapp_contact_name="Priya Private")
    async with database.session_scope() as session:
        event = await session.get(Event, event_id)
        event.payload = {"messages": [{"text": {"body": "private text"}}]}
        wamid, fingerprint = event.whatsapp_message_id, event.payload_fingerprint

    assert await _expire() == 1
    row = await _raw_row(event_id)
    for private in ("private text", "Priya", "15550001111", wamid):
        assert private not in row
    event = await _get(event_id)
    assert event.processing_status == ProcessingStatus.EXPIRED
    assert (event.whatsapp_phone_number_id, event.held_for_account_id) == (number, account_id)
    assert (event.payload_fingerprint, event.whatsapp_message_type) == (fingerprint, "text")
    assert event.processed_at is not None
    assert await _expire() == 0


async def test_within_90_days_it_is_kept_and_delivered_after_reconnection():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    event_id = await _hold(number, UNDER)
    assert await _expire() == 0
    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(event_id)]


async def test_too_old_is_never_delivered_even_before_the_clean_up_ran_and_blocks_nothing():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    old, recent = await _hold(number, OVER), await _hold(number, UNDER)
    await _set_route(number, account_id, connected=True)
    new = await _add(number)
    await outbox_worker.run_once()
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(recent), str(new)]
    assert (await _get(old)).processing_status == ProcessingStatus.HELD
    assert await _expire() == 1


async def test_reconnecting_and_disconnecting_again_does_not_restart_the_90_days():
    number, account_id = await _held_number()
    event_id = await _hold(number, UNDER)
    await _set_route(number, account_id, connected=True)  # no consumer queue: the delivery fails
    await outbox_worker.run_once()
    await _set_route(number, account_id, connected=False)
    await outbox_worker.run_once()
    await _received(event_id, OVER)
    assert await _expire() == 1


async def test_receipts_expire_too_several_at_once():
    number, _ = await _held_number()
    ids = [await _hold(number, OVER, field="whatsapp_statuses", whatsapp_failed_reason="to 15550001111") for _ in range(3)]
    assert await _expire() == 3
    for event_id in ids:
        assert "15550001111" not in await _raw_row(event_id)


async def test_every_undelivered_whatsapp_event_expires_and_nothing_else():
    gone = [
        await _add(_number(), status=ProcessingStatus.FAILED, last_error="no account (account disconnected)"),
        await _add(_number(), status=ProcessingStatus.FAILED, last_error="no account (no routing entry)"),
        await _add(_number(), status=ProcessingStatus.FAILED, last_error="broker away"),
        await _add(_number(), status=ProcessingStatus.FAILED),
        await _add(None, status=ProcessingStatus.FAILED),
        await _add(_number()),
    ]
    kept = [
        await _add(_number(), status=ProcessingStatus.PUBLISHED),
        await _add(None, field="comments"),
        await _add(None, field="messages", status=ProcessingStatus.FAILED, last_error="x (account disconnected)"),
    ]
    for event_id in (*gone, *kept):
        await _received(event_id, OVER)
    assert await _expire() == len(gone)
    for event_id in gone:
        assert (await _get(event_id)).processing_status == ProcessingStatus.EXPIRED
    for event_id in kept:
        assert (await _get(event_id)).whatsapp_message_text == "private text"


async def test_an_expired_event_can_not_be_requeued_or_stored_again(api):  # noqa: F811
    number, account_id = await _held_number()
    event_id = await _hold(number, OVER)
    fingerprint = (await _get(event_id)).payload_fingerprint
    await _expire()
    await _set_route(number, account_id, connected=True)
    response = await api.post(URL, headers=HEADERS, json={"dry_run": False, "include_disconnected": True})
    assert response.json()["data"]["requeued"] == 0
    held = await api.get("/api/v1/internal/events/whatsapp/held", headers=HEADERS)
    assert held.json()["data"] == []
    async with database.session_scope() as session:
        duplicate = await EventRepository(session).create_if_not_duplicate(
            meta_field="whatsapp_messages", payload={}, payload_fingerprint=fingerprint
        )
    assert duplicate is None


async def test_large_amounts_are_deleted_in_batches_and_two_workers_do_not_collide(monkeypatch):
    monkeypatch.setattr(outbox_worker, "_EXPIRY_BATCH_SIZE", 2)
    number, _ = await _held_number()
    for _ in range(7):
        await _hold(number, OVER)
    assert sum(await asyncio.gather(_expire(), _expire())) + await _expire() == 7


async def test_an_event_being_delivered_is_not_expired_under_the_delivery():
    number, account_id = await _held_number()
    event_id = await _hold(number, UNDER)
    async with database.session_scope() as delivering:
        assert await EventRepository(delivering).lock_held(account_id, received_after=utcnow() - OVER, limit=5)
        async with database.session_scope() as session:
            assert await EventRepository(session).expire_held(received_until=utcnow(), limit=5) == 0
    assert (await _get(event_id)).whatsapp_message_text == "private text"


async def test_the_loop_survives_a_failure_and_tries_again(monkeypatch):
    calls = []

    async def expire(*, settings):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database away")
        return 0

    monkeypatch.setattr(outbox_worker, "expire_held", expire)
    monkeypatch.setattr(outbox_worker, "_EXPIRY_RETRY_SECONDS", 0)
    task = asyncio.create_task(outbox_worker._expire_held_forever(get_settings()))
    await asyncio.sleep(0.1)
    task.cancel()
    assert len(calls) == 2


async def test_the_period_can_be_shortened_but_not_extended_or_turned_off(monkeypatch):
    assert Settings().whatsapp_held_retention_days == 90
    for invalid in (0, -1, 91):
        with pytest.raises(ValidationError):
            Settings(WHATSAPP_HELD_RETENTION_DAYS=invalid)
    monkeypatch.setattr(get_settings(), "whatsapp_held_retention_days", 30)
    number, _ = await _held_number()
    await _hold(number, timedelta(days=31))
    kept = await _hold(number, timedelta(days=29))
    assert await _expire() == 1
    assert (await _get(kept)).processing_status == ProcessingStatus.HELD
