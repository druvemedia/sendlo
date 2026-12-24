"""A payment webhook that cannot be processed leaves no customer data in the
log or in `last_error`. The database errors are real ones."""

import io
import json
import logging
import sys
import uuid

import pytest
from sqlalchemy import text

from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.webhook_service import RazorpayWebhookService
from app.workers import payment_outbox_worker
from sendlo_shared.logging import configure_logging
from tests.test_webhook_service import _settings, _sign

pytestmark = pytest.mark.asyncio

NAME, PHONE = "Meera (urgent)", "+919876543210"
SECRETS = ("Meera", "urgent", "9876543210")


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("payment-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    assert [secret for secret in SECRETS if secret in output] == []


STATEMENTS = {
    "duplicate": ("INSERT INTO privacy_check VALUES (:value, 1), (:value, 1)", "sqlstate=23505"),
    "constraint": ("INSERT INTO privacy_check VALUES (:value, -1)", "sqlstate=23514"),
    "wrong type": ("SELECT CAST(CAST(:value AS text) AS uuid)", "sqlstate=22P02"),
    "raw text": (None, "ValueError at payment_outbox_worker.py:"),
}


@pytest.mark.parametrize(("statement", "fact"), STATEMENTS.values(), ids=STATEMENTS)
@pytest.mark.parametrize("last_attempt", [False, True])
async def test_a_failure_is_logged_and_stored_without_customer_data(
    db_session, monkeypatch, logs, statement, fact, last_attempt
):
    async def fail(payload, *, session, razorpay):
        if statement is None:
            raise ValueError(f"cannot bill {NAME} at {PHONE}")
        async with session.begin_nested():
            await session.execute(text("CREATE TEMP TABLE privacy_check (contact text UNIQUE, n int CHECK (n > 0))"))
            await session.execute(text(statement), {"value": f"{NAME} {PHONE}"})

    monkeypatch.setitem(payment_outbox_worker._HANDLERS, "payment.captured", fail)
    repo = WebhookEventRepository(db_session)
    event = await repo.create_if_not_duplicate(
        event_type="payment.captured", payload={}, payload_fingerprint=uuid.uuid4().hex
    )
    settings = payment_outbox_worker.get_settings().model_copy(
        update={"outbox_max_publish_attempts": 1 if last_attempt else 5}
    )

    await payment_outbox_worker._process_event(
        event, session=db_session, event_repo=repo, settings=settings, razorpay=None
    )

    assert fact in event.last_error and event.publish_attempts == 1
    assert (event.next_retry_at is None) == last_attempt
    _assert_no_customer_data(event.last_error + logs.getvalue())
    if last_attempt:
        [line] = _lines(logs, "outbox.failed_permanently")
        assert line["error"] == event.last_error


@pytest.mark.parametrize("found_by", ["redis", "db"])
async def test_a_repeated_webhook_can_be_traced_to_the_stored_event(db_session, logs, found_by):
    class Redis:
        new = True

        async def acquire_idempotency_lock(self, key, *, ttl_seconds):
            return self.new

    redis_client = Redis()
    service = RazorpayWebhookService(
        settings=_settings(), webhook_event_repo=WebhookEventRepository(db_session), redis_client=redis_client
    )
    body = json.dumps({"event": "payment.captured", "id": uuid.uuid4().hex}).encode()
    delivery = {"raw_body": body, "signature_header": _sign(body), "provider_event_id": None}
    stored = await service.handle_webhook(**delivery)
    redis_client.new = found_by == "db"

    assert await service.handle_webhook(**delivery) is None

    [line] = _lines(logs, f"webhook.duplicate_skipped_{found_by}")
    assert line["fingerprint_ref"] == f"fp_{stored.payload_fingerprint[:16]}"
    assert stored.payload_fingerprint not in logs.getvalue()
