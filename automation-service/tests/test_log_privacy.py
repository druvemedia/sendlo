"""Failures in automation-service are logged without what customers wrote.

The database errors are real ones from PostgreSQL, the consumer runs against
a real RabbitMQ."""

import asyncio
import io
import json
import logging
import sys
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db.session import database
from app.main import app
from app.workers import comment_consumer
from sendlo_shared.event_bus import CommentReceivedEvent, EventConsumer, EventPublisher
from sendlo_shared.logging import configure_logging
from tests.test_automation_api import _auth_header, _create_payload
from tests.test_comment_consumer import _fresh_worker_connections  # noqa: F401 - used by name below

COMMENT, PHONE = "Meera (urgent), call", "+919876543210"
SECRETS = ("Meera", "urgent", "9876543210")


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("automation-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    assert [secret for secret in SECRETS if secret in output] == []


def test_the_api_logs_a_database_error_without_the_values(logs):
    """PostgreSQL stores no NUL character and quotes nothing, but SQLAlchemy lists every bound value."""
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/automation", headers=_auth_header(),
            json=_create_payload(message_template=f"{COMMENT} {PHONE}\x00"),
        )
    assert response.status_code == 500
    _assert_no_customer_data(response.text + logs.getvalue())
    [line] = _lines(logs, "unhandled_exception")
    assert "sqlstate=22021" in line["exc_info"] and "Traceback" in line["exc_info"]


STATEMENTS = {
    "duplicate": ("INSERT INTO privacy_check VALUES (:value, 1), (:value, 1)", "sqlstate=23505"),
    "constraint": ("INSERT INTO privacy_check VALUES (:value, -1)", "sqlstate=23514"),
    "wrong type": ("SELECT CAST(CAST(:value AS text) AS uuid)", "sqlstate=22P02"),
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fresh_worker_connections")
@pytest.mark.parametrize(("statement", "fact"), STATEMENTS.values(), ids=STATEMENTS)
async def test_the_consumer_logs_a_database_error_without_the_comment(logs, statement, fact):
    async def fail(event):
        async with database.session_factory() as session:  # never committed
            await session.execute(text("CREATE TEMP TABLE privacy_check (body text UNIQUE, n int CHECK (n > 0))"))
            await session.execute(text(statement), {"value": event.comment_text})

    queue = f"log-privacy-{uuid.uuid4().hex}"
    await EventConsumer(comment_consumer.rabbitmq_client).consume(
        queue_name=queue, routing_keys=["comment.received"], handler=fail
    )
    await EventPublisher(comment_consumer.rabbitmq_client).publish(
        CommentReceivedEvent(
            instagram_account_id=str(uuid.uuid4()), media_id="m", comment_id="c", commenter_instagram_id="u",
            comment_text=f"{COMMENT} {PHONE}",
        )
    )
    for _ in range(100):
        if _lines(logs, "rabbitmq.consume.handler_failed"):
            break
        await asyncio.sleep(0.05)

    [line] = _lines(logs, "rabbitmq.consume.handler_failed")
    assert fact in line["exc_info"] and line["queue"] == queue
    _assert_no_customer_data(logs.getvalue())
