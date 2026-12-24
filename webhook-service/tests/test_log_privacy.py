"""Failures in webhook-service are logged and stored without customers' data.

The database errors are real ones from PostgreSQL, because its own text quotes
the rejected row. No Meta call is made.
"""

import hashlib
import hmac
import io
import json
import logging
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db.session import database
from app.main import app
from app.main import settings as app_settings
from app.models.event import Event
from app.repositories.event_repository import EventRepository
from app.services.payload_parser import item_fingerprint
from app.workers import outbox_worker
from sendlo_shared.logging import configure_logging
from sendlo_shared.logging.privacy import message_ref, safe_error_text

MESSAGE = 'Order "42"\nfor (Meera), it\'s urgent'
WA_ID = "447911123456"
SECRETS = ("Order", "Meera", "urgent", WA_ID, "wamid.")
APP_SECRET = "test-secret-for-log-privacy"


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("webhook-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


@pytest_asyncio.fixture
async def fresh_database():
    await database.dispose()
    yield
    await database.dispose()


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    for secret in SECRETS:
        assert secret not in output


def _message(wamid: str, body: str = MESSAGE) -> dict:
    return {"from": WA_ID, "id": wamid, "timestamp": "1700000000", "type": "text", "text": {"body": body}}


def _post(message: dict):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba-1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": f"log-privacy-{uuid.uuid4().hex}"},
                    "contacts": [{"wa_id": WA_ID, "profile": {"name": "Meera"}}],
                    "messages": [message],
                },
            }],
        }],
    }
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.post("/api/v1/webhook", content=body, headers={"X-Hub-Signature-256": signature})


@pytest.fixture
def signed_webhooks(monkeypatch):
    monkeypatch.setattr(app_settings, "meta_app_secret", APP_SECRET)


def _event(**values) -> Event:
    return Event(**{
        "id": uuid.uuid4(), "payload": {}, "payload_fingerprint": uuid.uuid4().hex, "meta_field": "whatsapp_messages",
        "whatsapp_phone_number_id": "123", "whatsapp_contact_wa_id": WA_ID, "whatsapp_message_text": MESSAGE,
        "whatsapp_message_type": "text", **values,
    })


_CAST = text("SELECT CAST(CAST(:value AS text) AS uuid)").bindparams(value=f"{MESSAGE} {WA_ID}")
_CHECK = text("INSERT INTO log_privacy_check VALUES (:wa_id, :body, -1)").bindparams(wa_id=WA_ID, body=MESSAGE)
_SAME_KEY = f"{WA_ID} {MESSAGE}"  # PostgreSQL quotes it: "Key (...)=(...) already exists"

# What to execute, or the events to store; and what the log line must still say.
DATABASE_ERRORS = {
    "duplicate": (lambda: [_event(payload_fingerprint=_SAME_KEY), _event(payload_fingerprint=_SAME_KEY)],
                  ("sqlstate=23505", "table_name=events", "constraint_name=uq_events_payload_fingerprint")),
    "not null": (lambda: [_event(meta_field=None)], ("sqlstate=23502", "table_name=events", "column_name=meta_field")),
    "check": (lambda: _CHECK, ("sqlstate=23514", "table_name=log_privacy_check")),
    "too long": (lambda: [_event(whatsapp_contact_wa_id=WA_ID * 9)], ("sqlstate=22001",)),
    "unstorable": (lambda: [_event(whatsapp_message_text=f"{MESSAGE}\x00")], ("sqlstate=22021",)),
    "wrong type": (lambda: [_event(publish_attempts=MESSAGE)], ("driver_error=DataError",)),
    "invalid cast": (lambda: _CAST, ("sqlstate=22P02",)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("cause", "facts"), DATABASE_ERRORS.values(), ids=DATABASE_ERRORS.keys())
async def test_a_real_database_error_is_logged_without_the_row(fresh_database, logs, cause, facts):
    async with database.session_factory() as session:  # never committed
        await session.execute(text("CREATE TEMP TABLE log_privacy_check (wa_id text, body text, n int CHECK (n > 0))"))
        work = cause()
        with pytest.raises(DBAPIError) as caught:
            if isinstance(work, list):
                for event in work:
                    session.add(event)
                    await session.flush()
            else:
                await session.execute(work)
        logging.getLogger("webhook-service.test").error("store.failed", exc_info=caught.value)
        await session.rollback()

    [line] = _lines(logs, "store.failed")
    _assert_no_customer_data(logs.getvalue())
    _assert_no_customer_data(safe_error_text(caught.value))
    for fact in ("Traceback (most recent call last)", *facts):
        assert fact in line["exc_info"]


def test_a_webhook_that_cannot_be_stored_is_logged_without_the_message(signed_webhooks, logs):
    response = _post(_message(f"wamid.{uuid.uuid4().hex}", body=f"{MESSAGE}\x00"))

    assert response.status_code == 500
    _assert_no_customer_data(response.text)
    _assert_no_customer_data(logs.getvalue())
    [line] = _lines(logs, "unhandled_exception")
    assert line["path"] == "/api/v1/webhook" and "sqlstate=22021" in line["exc_info"]
    [line] = _lines(logs, "http.request.failed")
    assert line["request_id"]


def test_an_unexpected_error_in_the_api_is_logged_without_its_text(signed_webhooks, logs, monkeypatch):
    async def fail(self, *args, **kwargs):
        raise KeyError(f"{MESSAGE} {WA_ID}") from ValueError(MESSAGE)

    monkeypatch.setattr(EventRepository, "create_if_not_duplicate", fail)
    response = _post(_message(f"wamid.{uuid.uuid4().hex}"))

    assert response.status_code == 500
    _assert_no_customer_data(response.text)
    _assert_no_customer_data(logs.getvalue())
    [line] = _lines(logs, "unhandled_exception")
    for expected in ("ValueError", "KeyError", "direct cause", "webhook_service.py", "test_log_privacy.py", ", line "):
        assert expected in line["exc_info"]


def test_a_repeated_webhook_can_be_traced_to_the_stored_event(signed_webhooks, logs):
    message = _message(f"wamid.{uuid.uuid4().hex}")
    assert _post(message).status_code == 200
    assert _post(message).status_code == 200

    skipped = _lines(logs, "webhook.duplicate_skipped_redis") + _lines(logs, "webhook.duplicate_skipped_db")
    assert [line["fingerprint_ref"] for line in skipped] == [f"fp_{item_fingerprint(message)[:16]}"]
    _assert_no_customer_data(logs.getvalue())


@pytest.mark.asyncio
@pytest.mark.parametrize("last_attempt", [False, True])
async def test_an_event_that_cannot_be_published_leaves_no_customer_data(db_session, monkeypatch, logs, last_attempt):
    """A pydantic error quotes the value it refuses, in the traceback and in `last_error`."""
    wamid = f"wamid.{uuid.uuid4().hex}"
    event = _event(whatsapp_message_id=wamid)
    db_session.add(event)
    await db_session.flush()

    async def connected(*args):
        return SimpleNamespace(whatsapp_account_id=str(uuid.uuid4()), connected=True)

    async def refuse(event, account_id):
        outbox_worker.WhatsAppMessageReceivedEvent(whatsapp_account_id=[f"{MESSAGE} {WA_ID}"], wa_message_id=wamid)

    monkeypatch.setattr(outbox_worker, "read_routing_entry", connected)
    monkeypatch.setattr(outbox_worker, "_publish_whatsapp", refuse)
    settings = outbox_worker.get_settings().model_copy(update={"outbox_max_publish_attempts": 1 if last_attempt else 5})
    await outbox_worker._process_whatsapp_event(event, event_repo=EventRepository(db_session), settings=settings)

    _assert_no_customer_data(logs.getvalue())
    _assert_no_customer_data(event.last_error)
    assert "ValidationError" in event.last_error and "whatsapp_account_id" in event.last_error
    [line] = _lines(logs, "outbox.failed_permanently" if last_attempt else "outbox.retry_scheduled")
    [failed] = _lines(logs, "outbox.publish_failed")
    assert "ValidationError" in failed["exc_info"] and "Traceback" in failed["exc_info"]
    assert line["event_id"] == str(event.id) and line["whatsapp_message_id"] == message_ref(wamid)


@pytest.mark.asyncio
@pytest.mark.parametrize("last_attempt", [False, True])
async def test_an_instagram_message_id_is_logged_as_a_reference_only(db_session, logs, last_attempt):
    """Nothing in the text of an Instagram id tells `redact` what it is."""
    mid, postback = f"aWdfZAG1faXRlbToxOk{uuid.uuid4().hex}ZD", f"m_{uuid.uuid4().hex}"
    event = _event(meta_field="messages", meta_message_id=mid, postback_mid=postback)
    db_session.add(event)
    await db_session.flush()
    settings = outbox_worker.get_settings().model_copy(update={"outbox_max_publish_attempts": 1 if last_attempt else 5})

    await outbox_worker._handle_failure(event, event_repo=EventRepository(db_session), settings=settings, error="x")

    [line] = _lines(logs, "outbox.failed_permanently" if last_attempt else "outbox.retry_scheduled")
    assert (line["meta_message_id"], line["postback_mid"]) == (message_ref(mid), message_ref(postback))
    assert mid not in logs.getvalue() and postback not in logs.getvalue()
    assert (event.meta_message_id, event.postback_mid) == (mid, postback)


@pytest.mark.parametrize("module", ["app.main", "outbox worker"])
def test_both_processes_switch_the_protection_on(module):
    code = {
        "app.main": "import app.main\n",
        "outbox worker": (
            "import asyncio\n"
            "from app.workers import outbox_worker\n"
            "async def stop(): raise SystemExit\n"
            "outbox_worker._connect_with_retry = stop\n"
            "try: asyncio.run(outbox_worker.run_forever())\n"
            "except SystemExit: pass\n"
        ),
    }[module] + (
        "import logging\n"
        "from sendlo_shared.logging.privacy import RedactingFormatter\n"
        "assert [type(h.formatter) for h in logging.getLogger().handlers] == [RedactingFormatter]\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
