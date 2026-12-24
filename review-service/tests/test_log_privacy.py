"""An event that cannot be published leaves no customer data in the log or in
`last_error`."""

import io
import json
import logging
import sys

import pytest

from app.core.config import get_settings
from app.models.enums import OutboxStatus
from app.models.review_outbox import ReviewOutbox
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.workers import review_event_publisher as worker
from sendlo_shared.logging import configure_logging
from tests.test_outbox_publisher import _rating_event

pytestmark = pytest.mark.asyncio

FEEDBACK, PHONE = "Meera was rude (urgent)", "+919876543210"
SECRETS = ("Meera", "urgent", "9876543210")


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("review-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    assert [secret for secret in SECRETS if secret in output] == []


async def test_a_payload_that_is_not_an_event(db_session, logs):
    """pydantic quotes the value it refuses."""
    row = ReviewOutbox(event_name="review.rating_selected", payload={"rating": f"{FEEDBACK} {PHONE}"})
    db_session.add(row)
    await db_session.flush()

    await worker._process_row(row, repo=ReviewOutboxRepository(db_session), settings=get_settings())

    assert row.processing_status == OutboxStatus.FAILED
    assert row.last_error.startswith("deserialize failed: ") and "rating: int_parsing" in row.last_error
    _assert_no_customer_data(row.last_error + logs.getvalue())
    [line] = _lines(logs, "review_outbox.deserialize_failed")
    assert "Traceback" in line["exc_info"] and line["outbox_id"] == str(row.id)


@pytest.mark.parametrize("last_attempt", [False, True])
async def test_a_publish_error_that_quotes_the_event(db_session, monkeypatch, logs, last_attempt):
    async def refuse(event):
        raise RuntimeError(f"cannot publish {FEEDBACK} from {PHONE}")

    monkeypatch.setattr(worker.event_publisher, "publish", refuse)
    row = await ReviewOutboxRepository(db_session).enqueue(_rating_event())
    settings = get_settings().model_copy(update={"outbox_max_publish_attempts": 1 if last_attempt else 5})

    await worker._process_row(row, repo=ReviewOutboxRepository(db_session), settings=settings)

    assert row.processing_status == (OutboxStatus.FAILED if last_attempt else OutboxStatus.PENDING)
    assert row.last_error.startswith("RuntimeError at review_event_publisher.py:")
    _assert_no_customer_data(row.last_error + logs.getvalue())
