"""WA-3 retention, the two defects found in review: an expired message survived inside another event's copy of the same
webhook POST, and events of numbers Sendlo no longer knows never expired. Events are received through the real route."""

import asyncio
import hashlib
import hmac
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import ProcessingStatus
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.workers import outbox_worker
from sendlo_shared.cache import whatsapp_account_cache_key
from sendlo_shared.utils import utcnow
from tests.test_whatsapp_held_events import _drain, _held_number, _set_route
from tests.test_whatsapp_held_retention import OVER, UNDER, _expire, _raw_row, _received
from tests.test_whatsapp_recovery import (  # noqa: F401 - fixtures
    HEADERS,
    URL,
    _add,
    _consumer_queue,
    _environment,
    _get,
    _make_due,
    _number,
    api,
)

pytestmark = pytest.mark.asyncio
SECRET = "retention-test-app-secret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "meta_app_secret", SECRET)


def _message(body: str, sender: str) -> dict:
    return {"from": sender, "id": f"wamid.{uuid.uuid4().hex}", "timestamp": "1764579600", "type": "text",
            "text": {"body": body}}


def _change(number: str, *messages: dict, statuses: tuple = ()) -> dict:
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "1555", "phone_number_id": number},
        "contacts": [{"wa_id": m["from"], "profile": {"name": f"Name {m['from']}"}} for m in messages],
    }
    if messages:
        value["messages"] = list(messages)
    if statuses:
        value["statuses"] = list(statuses)
    return {"field": "messages", "value": value}


def _webhook(*changes: dict) -> dict:
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": list(changes)}]}


async def _post(api, payload: dict) -> int:  # noqa: F811
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    response = await api.post("/api/v1/webhook", content=body, headers={"X-Hub-Signature-256": signature})
    assert response.status_code == 200
    return response.json()["data"]["events_recorded"]


async def _event_of(number: str, body: str | None = None) -> Event:
    async with database.session_scope() as session:
        stmt = select(Event).where(Event.whatsapp_phone_number_id == number)
        if body is not None:
            stmt = stmt.where(Event.whatsapp_message_text == body)
        return (await session.scalars(stmt)).one()


async def _whole_table() -> str:
    async with database.session_scope() as session:
        return await session.scalar(text("SELECT coalesce(json_agg(e), '[]')::text FROM webhook.events e"))


async def _fail_permanently(event_id: uuid.UUID) -> None:
    for _ in range(get_settings().outbox_max_publish_attempts):
        await _make_due(event_id)
        await outbox_worker.run_once()
    assert (await _get(event_id)).processing_status == ProcessingStatus.FAILED


# --- Defect A: one webhook, several numbers ---


@pytest.mark.parametrize("other_connected", [True, False], ids=["other-delivered", "other-held"])
async def test_expiry_removes_every_copy_and_leaves_the_other_numbers_message(api, other_connected):  # noqa: F811
    queue = await _consumer_queue()
    (old_number, old_account), (other_number, other_account) = await _held_number(), await _held_number()
    await _set_route(other_number, other_account, connected=other_connected)
    old, other = _message("OLD-SECRET", "15550001111"), _message("OTHER-TEXT", "15550002222")
    assert await _post(api, _webhook(_change(old_number, old), _change(other_number, other))) == 2
    await outbox_worker.run_once()
    old_id, other_id = (await _event_of(old_number)).id, (await _event_of(other_number)).id
    await _received(old_id, OVER)
    await _received(other_id, UNDER)
    await _drain(queue)

    assert await _expire() == 1

    table = await _whole_table()
    for private in ("OLD-SECRET", "15550001111", old["id"]):
        assert private not in table
    kept = await _get(other_id)
    assert (kept.whatsapp_message_text, kept.whatsapp_contact_wa_id) == ("OTHER-TEXT", "15550002222")
    assert kept.payload == _webhook(_change(other_number, other))
    assert kept.processing_status == (ProcessingStatus.PUBLISHED if other_connected else ProcessingStatus.HELD)

    await _set_route(old_number, old_account, connected=True)
    await _set_route(other_number, other_account, connected=True)
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == ([] if other_connected else [str(other_id)])


async def test_messages_and_receipts_of_one_number_are_stored_apart_too(api):  # noqa: F811
    number, _ = await _held_number()
    first, second = _message("FIRST", "15550001111"), _message("SECOND", "15550002222")
    receipt = {"id": "wamid.sent", "status": "failed", "timestamp": "1764579600", "recipient_id": "15550003333",
               "errors": [{"code": 131026, "title": "Undeliverable"}]}
    assert await _post(api, _webhook(_change(number, first, second, statuses=(receipt,)))) == 3
    assert (await _event_of(number, "FIRST")).payload == _webhook(_change(number, first))
    assert (await _event_of(number, "SECOND")).payload == _webhook(_change(number, second))
    async with database.session_scope() as session:
        stored = await session.scalar(select(Event.payload).where(Event.meta_field == "whatsapp_statuses"))
    value = stored["entry"][0]["changes"][0]["value"]
    assert (value["statuses"], "messages" in value, "contacts" in value) == ([receipt], False, False)


async def test_rows_stored_before_the_fix_are_reduced_to_their_own_message(api):  # noqa: F811
    """Such rows, whatever their status, hold the whole POST; nothing links them to the message that expires."""
    (old_number, _), (other_number, _) = await _held_number(), await _held_number()
    old, other = _message("OLD-SECRET", "15550001111"), _message("OTHER-TEXT", "15550002222")
    whole = _webhook(_change(old_number, old), _change(other_number, other))
    await _post(api, whole)
    await outbox_worker.run_once()
    async with database.session_scope() as session:
        await session.execute(
            text("UPDATE webhook.events SET payload = CAST(:whole AS jsonb), event_version = 1"),
            {"whole": json.dumps(whole)},
        )
        instagram = Event(meta_field="comments", payload=whole, payload_fingerprint=uuid.uuid4().hex)
        session.add(instagram)
        await session.flush()
        instagram_id = instagram.id
        unrecognised = Event(meta_field="whatsapp_messages", payload=whole, payload_fingerprint="unknown",
                             whatsapp_message_text="kept in its column")
        session.add(unrecognised)
        await session.flush()
        unrecognised_id = unrecognised.id
    await _received((await _event_of(old_number)).id, OVER)

    assert await _expire() == 1
    assert (await _event_of(other_number)).payload == _webhook(_change(other_number, other))
    assert (await _get(unrecognised_id)).payload == {}
    assert (await _get(unrecognised_id)).whatsapp_message_text == "kept in its column"
    assert (await _get(instagram_id)).payload == whole  # Instagram rows are not ours to change
    async with database.session_scope() as session:
        await session.delete(await session.get(Event, instagram_id))
    assert "OLD-SECRET" not in await _whole_table()
    assert await _expire() == 0


# --- Defect B: no account behind the number any more ---


async def test_a_message_held_for_an_account_that_is_then_deleted_expires():
    queue = await _consumer_queue()
    number, account_id = await _held_number()
    event_id = await _add(number, whatsapp_contact_name="Priya Private")
    await outbox_worker.run_once()
    await outbox_worker.redis_client.client.delete(whatsapp_account_cache_key(number))
    await _received(event_id, OVER)

    assert await _expire() == 1
    before = await _raw_row(event_id)
    assert await _expire() == 0 and await _expire() == 0  # repeating changes nothing
    assert await _raw_row(event_id) == before
    for private in ("private text", "Priya", "15550001111", "wamid"):
        assert private not in before
    event = await _get(event_id)
    assert event.processing_status == ProcessingStatus.EXPIRED
    assert (event.whatsapp_phone_number_id, event.held_for_account_id) == (number, account_id)

    await _set_route(number, account_id, connected=True)
    await outbox_worker.run_once()
    assert await _drain(queue) == []


async def test_a_message_for_a_number_sendlo_does_not_know_expires_and_can_not_be_replayed(api):  # noqa: F811
    queue, number = await _consumer_queue(), _number()
    await _post(api, _webhook(_change(number, _message("ORPHAN-SECRET", "15550001111"))))
    event_id = (await _event_of(number)).id
    await _fail_permanently(event_id)
    await _received(event_id, OVER)

    # The clean-up is late, and the number is connected (again): still not to be delivered.
    await _set_route(number, uuid.uuid4(), connected=True)
    request = {"dry_run": False, "include_disconnected": True}
    response = await api.post(URL, headers=HEADERS, json=request)
    assert (response.json()["data"]["requeued"], response.json()["data"]["failed"]) == (0, 0)

    assert await _expire() == 1
    table = await _whole_table()
    assert "ORPHAN-SECRET" not in table and "15550001111" not in table
    response = await api.post(URL, headers=HEADERS, json=request)
    assert response.json()["data"]["requeued"] == 0
    await outbox_worker.run_once()
    assert await _drain(queue) == []


async def test_a_pending_message_past_its_time_is_not_delivered_and_expires():
    """For example after the worker was stopped for a long time."""
    queue, number = await _consumer_queue(), _number()
    await _set_route(number, uuid.uuid4(), connected=True)
    old, recent = await _received(await _add(number), OVER), await _received(await _add(number), UNDER)
    assert await outbox_worker.run_once() == 1
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(recent)]
    assert (await _get(old)).processing_status == ProcessingStatus.PENDING
    assert await _expire() == 1
    assert "private text" not in await _raw_row(old)


async def test_orphaned_messages_within_their_time_are_kept_and_can_still_be_requeued(api):  # noqa: F811
    queue, number = await _consumer_queue(), _number()
    event_id = await _add(number)
    await _fail_permanently(event_id)
    await _received(event_id, UNDER)
    assert await _expire() == 0
    await _set_route(number, uuid.uuid4(), connected=True)
    response = await api.post(URL, headers=HEADERS, json={"dry_run": False})
    assert response.json()["data"]["requeued"] == 1
    await outbox_worker.run_once()
    assert [d["correlation_id"] for d in await _drain(queue)] == [str(event_id)]


# --- The deadline itself, and concurrency ---


async def test_at_the_exact_deadline_an_event_expires_and_is_not_delivered():
    number, account_id = await _held_number()
    event_id = await _add(number)
    await outbox_worker.run_once()
    received = (await _get(event_id)).created_at
    async with database.session_scope() as session:
        events = EventRepository(session)
        assert await events.lock_held(account_id, received_after=received, limit=5) == []
        assert await events.expire_held(received_until=received - timedelta(microseconds=1), limit=5) == 0
        assert await events.expire_held(received_until=received, limit=5) == 1


async def test_clean_up_and_delivery_never_both_take_the_same_pending_event(monkeypatch):
    """The worker reads its batch first and publishes later; the clean-up may run in between."""
    queue, number = await _consumer_queue(), _number()
    await _set_route(number, uuid.uuid4(), connected=True)
    event_id = await _add(number)
    read = outbox_worker.read_routing_entry

    async def slow_read(client, phone_number_id):
        await _received(event_id, OVER)  # its time ends just now ...
        assert await _expire() == 1  # ... and the clean-up gets it first
        return await read(client, phone_number_id)

    monkeypatch.setattr(outbox_worker, "read_routing_entry", slow_read)
    await outbox_worker.run_once()
    assert await _drain(queue) == []
    assert (await _get(event_id)).processing_status == ProcessingStatus.EXPIRED


async def test_two_clean_ups_at_once_and_a_retry_after_a_partial_failure(monkeypatch):
    monkeypatch.setattr(outbox_worker, "_EXPIRY_BATCH_SIZE", 2)
    ids = [await _received(await _add(_number(), status=ProcessingStatus.FAILED), OVER) for _ in range(7)]
    expire, calls = EventRepository.expire_held, []

    async def fails_second_time(self, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError("database away")
        return await expire(self, **kwargs)

    monkeypatch.setattr(EventRepository, "expire_held", fails_second_time)
    with pytest.raises(ConnectionError):
        await _expire()
    states = [(await _get(i)).processing_status for i in ids]
    assert states.count(ProcessingStatus.EXPIRED) == 2  # the finished batch stays finished
    assert sum(await asyncio.gather(_expire(), _expire())) + await _expire() == 5
    assert "private text" not in await _whole_table()


async def test_delivered_messages_keep_their_own_content():
    event_id = await _received(await _add(_number(), status=ProcessingStatus.PUBLISHED), OVER + OVER)
    assert await _expire() == 0
    assert (await _get(event_id)).whatsapp_message_text == "private text"
    assert (await _get(event_id)).created_at < utcnow() - OVER
