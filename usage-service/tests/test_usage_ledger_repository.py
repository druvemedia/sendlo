"""Usage & Limits Tracking, Phase 4 (scaffold): pins the ledger's
idempotency contract (`(event_id, metric)` unique, duplicate insert is a
safe no-op returning `None`, not an unhandled exception) — this is what
Phase 6/7's event consumers will rely on."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.usage_period import UsagePeriod
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository

pytestmark = pytest.mark.asyncio


async def _make_period(db_session, *, user_id: uuid.UUID) -> UsagePeriod:
    now = datetime.now(timezone.utc)
    period = UsagePeriod(user_id=user_id, period_start=now, period_end=now + timedelta(days=30))
    return await UsagePeriodRepository(db_session).create(period)


async def test_record_if_not_duplicate_creates_a_row(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)

    entry = await repo.record_if_not_duplicate(
        event_id="evt-1", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )

    assert entry is not None
    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_dm") == 1


async def test_duplicate_event_id_and_metric_is_a_safe_no_op(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)
    kwargs = dict(
        event_id="evt-dup", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )

    first = await repo.record_if_not_duplicate(**kwargs)
    second = await repo.record_if_not_duplicate(**kwargs)

    assert first is not None
    assert second is None  # duplicate, not double-counted
    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_dm") == 1


async def test_same_event_id_different_metric_is_not_a_duplicate(db_session):
    """One DM send consumes both monthly_dm and monthly_messages (see
    resolve_consumption_keys) - both rows share event_id but must both be
    recorded, since the uniqueness is (event_id, metric), not event_id alone."""
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)
    occurred_at = datetime.now(timezone.utc)

    dm_entry = await repo.record_if_not_duplicate(
        event_id="evt-paired", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        occurred_at=occurred_at, source_event_name="dm.sent",
    )
    total_entry = await repo.record_if_not_duplicate(
        event_id="evt-paired", user_id=user_id, usage_period_id=period.id, metric="monthly_messages",
        occurred_at=occurred_at, source_event_name="dm.sent",
    )

    assert dm_entry is not None
    assert total_entry is not None
    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_dm") == 1
    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_messages") == 1


async def test_sum_for_period_aggregates_quantity_across_multiple_rows(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)

    for i in range(3):
        await repo.record_if_not_duplicate(
            event_id=f"evt-{i}", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
            occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
        )

    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_dm") == 3


async def test_sum_for_period_is_zero_when_nothing_recorded(db_session):
    period = await _make_period(db_session, user_id=uuid.uuid4())
    repo = UsageLedgerRepository(db_session)

    assert await repo.sum_for_period(usage_period_id=period.id, metric="monthly_dm") == 0
