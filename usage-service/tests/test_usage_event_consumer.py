"""Tests for `handle_event` — the per-message handler
`app/workers/usage_event_consumer.py` wires into `EventConsumer.consume`.
Calls it directly (no real RabbitMQ needed) against the real DB, same
pattern as analytics-service's `test_event_consumer_worker.py`.
"""

import uuid

import pytest

from app.db.session import database
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository
from app.workers.usage_event_consumer import handle_event
from sendlo_shared.event_bus import AutomationMatchedEvent, DMSentEvent, PublicReplySentEvent
from sendlo_shared.usage import current_usage_period

pytestmark = pytest.mark.asyncio


async def _ledger_rows(user_id: uuid.UUID) -> list:
    async with database.session_scope() as session:
        period_repo = UsagePeriodRepository(session)
        period = await period_repo.get_current_for_user(user_id)
        if period is None:
            return []
        return await UsageLedgerRepository(session).list_for_period(usage_period_id=period.id)


async def test_automation_matched_event_records_a_single_automation_runs_row():
    user_id = uuid.uuid4()
    event = AutomationMatchedEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        comment_id="comment-1",
        recipient_id="fan-1",
        matched_keyword="guide",
        message="hi",
        dry_run=False,
        comment_created_at=current_usage_period()[0],
    )

    await handle_event(event)

    rows = await _ledger_rows(user_id)
    assert [r.metric for r in rows] == ["automation_runs"]
    assert rows[0].source_event_name == "automation.matched"
    assert rows[0].event_id == event.event_id


async def test_dry_run_automation_matched_event_records_nothing():
    user_id = uuid.uuid4()
    event = AutomationMatchedEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        comment_id="comment-1",
        recipient_id="fan-1",
        matched_keyword="guide",
        message="hi",
        dry_run=True,
        comment_created_at=current_usage_period()[0],
    )

    await handle_event(event)

    assert await _ledger_rows(user_id) == []


async def test_dm_sent_event_records_paired_monthly_dm_and_monthly_messages_rows():
    user_id = uuid.uuid4()
    event = DMSentEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        recipient_id="fan-1",
        delivery_id=str(uuid.uuid4()),
        success=True,
    )

    await handle_event(event)

    rows = await _ledger_rows(user_id)
    assert {r.metric for r in rows} == {"monthly_dm", "monthly_messages"}
    assert all(r.event_id == event.event_id for r in rows)


async def test_failed_dm_sent_event_records_nothing():
    """A failed send already had its Redis reservation released - a ledger
    row here would make the ledger diverge from what the gate actually
    counted."""
    user_id = uuid.uuid4()
    event = DMSentEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        recipient_id="fan-1",
        delivery_id=str(uuid.uuid4()),
        success=False,
        error_message="Meta API 500",
    )

    await handle_event(event)

    assert await _ledger_rows(user_id) == []


async def test_public_reply_sent_event_records_paired_monthly_comments_and_monthly_messages_rows():
    user_id = uuid.uuid4()
    event = PublicReplySentEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        comment_id="comment-1",
        reply_comment_id="reply-1",
        success=True,
    )

    await handle_event(event)

    rows = await _ledger_rows(user_id)
    assert {r.metric for r in rows} == {"monthly_comments", "monthly_messages"}


async def test_handle_event_is_idempotent_on_redelivery():
    user_id = uuid.uuid4()
    event = AutomationMatchedEvent(
        automation_id=str(uuid.uuid4()),
        user_id=str(user_id),
        instagram_account_id=str(uuid.uuid4()),
        comment_id="comment-1",
        recipient_id="fan-1",
        matched_keyword="guide",
        message="hi",
        dry_run=False,
        comment_created_at=current_usage_period()[0],
    )

    await handle_event(event)
    await handle_event(event)  # simulated RabbitMQ redelivery of the same message

    rows = await _ledger_rows(user_id)
    assert len(rows) == 1
