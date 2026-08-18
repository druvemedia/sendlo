"""Usage & Limits Tracking, Phase 4 (scaffold): pins the ledger's
idempotency contract (`(event_id, metric)` unique, duplicate insert is a
safe no-op returning `None`, not an unhandled exception) — this is what
Phase 6/7's event consumers will rely on."""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.models.usage_period import UsagePeriod
from app.repositories.usage_ledger_repository import UsageLedgerRepository
from app.repositories.usage_period_repository import UsagePeriodRepository

pytestmark = pytest.mark.asyncio

# Super Admin Control Plane project, Part J3's `sum_by_day_in_range` scans
# the whole ledger with no user scope — a fixed date safely in the past,
# nowhere near any other test's `now()`-based `occurred_at`, keeps these
# assertions exact-value against the shared dev DB (same convention as
# payment-service's equivalent summary tests).
_SUMMARY_DAY = date(2020, 5, 10)
_SUMMARY_AT = datetime(2020, 5, 10, 14, 0, 0, tzinfo=timezone.utc)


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


# ----------------------------------------------------------------------
# Historical/trend usage (Super Admin Control Plane project, Part J3).
# ----------------------------------------------------------------------
async def test_sum_by_day_in_range_groups_by_day_and_metric(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)

    await repo.record_if_not_duplicate(
        event_id="evt-day-1a", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        quantity=3, occurred_at=_SUMMARY_AT, source_event_name="dm.sent",
    )
    await repo.record_if_not_duplicate(
        event_id="evt-day-1b", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        quantity=2, occurred_at=_SUMMARY_AT.replace(hour=20), source_event_name="dm.sent",
    )
    await repo.record_if_not_duplicate(
        event_id="evt-day-1c", user_id=user_id, usage_period_id=period.id, metric="automation_runs",
        quantity=1, occurred_at=_SUMMARY_AT, source_event_name="automation.matched",
    )
    # A different day, same metric — must land in its own bucket.
    await repo.record_if_not_duplicate(
        event_id="evt-day-2", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        quantity=10, occurred_at=_SUMMARY_AT + timedelta(days=1), source_event_name="dm.sent",
    )

    rows = await repo.sum_by_day_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)

    by_metric = {metric: total for _, metric, total in rows}
    assert by_metric["monthly_dm"] == 5  # 3 + 2, same day, two rows within the same UTC day merged
    assert by_metric["automation_runs"] == 1
    assert all(day == _SUMMARY_DAY for day, _, _ in rows)  # the next-day row is outside date_to


async def test_sum_by_day_in_range_excludes_outside_window(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)

    await repo.record_if_not_duplicate(
        event_id="evt-outside", user_id=user_id, usage_period_id=period.id, metric="monthly_dm",
        occurred_at=_SUMMARY_AT - timedelta(days=10), source_event_name="dm.sent",
    )

    rows = await repo.sum_by_day_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)
    assert rows == []


async def test_sum_current_period_by_user_groups_per_user(db_session):
    """Notification Platform project, Gate 6: the batched query the
    usage-threshold scheduled check relies on to avoid an N+1 — ONE query
    returns every user's current-period total for one metric."""
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    period_a = await _make_period(db_session, user_id=user_a)
    period_b = await _make_period(db_session, user_id=user_b)
    repo = UsageLedgerRepository(db_session)

    await repo.record_if_not_duplicate(
        event_id="evt-a1", user_id=user_a, usage_period_id=period_a.id, metric="monthly_dm",
        quantity=5, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )
    await repo.record_if_not_duplicate(
        event_id="evt-a2", user_id=user_a, usage_period_id=period_a.id, metric="monthly_dm",
        quantity=3, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )
    await repo.record_if_not_duplicate(
        event_id="evt-b1", user_id=user_b, usage_period_id=period_b.id, metric="monthly_dm",
        quantity=2, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )

    rows = await repo.sum_current_period_by_user(metric="monthly_dm")
    by_user = {user_id: total for user_id, total, _ in rows}

    assert by_user[user_a] == 8
    assert by_user[user_b] == 2


async def test_sum_current_period_by_user_excludes_stale_periods(db_session):
    user_id = uuid.uuid4()
    stale_period = UsagePeriod(
        user_id=user_id, period_start=datetime(2020, 1, 1, tzinfo=timezone.utc),
        period_end=datetime(2020, 2, 1, tzinfo=timezone.utc), is_current=False,
    )
    stale_period = await UsagePeriodRepository(db_session).create(stale_period)
    repo = UsageLedgerRepository(db_session)

    await repo.record_if_not_duplicate(
        event_id="evt-stale", user_id=user_id, usage_period_id=stale_period.id, metric="monthly_dm",
        quantity=999, occurred_at=datetime.now(timezone.utc), source_event_name="dm.sent",
    )

    rows = await repo.sum_current_period_by_user(metric="monthly_dm")
    assert user_id not in {row_user_id for row_user_id, _, _ in rows}


async def test_sum_current_period_by_user_excludes_other_metrics(db_session):
    user_id = uuid.uuid4()
    period = await _make_period(db_session, user_id=user_id)
    repo = UsageLedgerRepository(db_session)

    await repo.record_if_not_duplicate(
        event_id="evt-other-metric", user_id=user_id, usage_period_id=period.id, metric="automation_runs",
        quantity=50, occurred_at=datetime.now(timezone.utc), source_event_name="automation.matched",
    )

    rows = await repo.sum_current_period_by_user(metric="monthly_dm")
    assert user_id not in {row_user_id for row_user_id, _, _ in rows}
