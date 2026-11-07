"""Integration tests for `DailyMetricsRepository`, against the real
(migrated) `analytics` schema. `count_distinct_active_workspaces` is the
most important test here — it's the query that makes WAU/MAU correct
(never a sum of per-day DAU counts).
"""

import uuid
from datetime import date

import pytest

from app.repositories.daily_metrics_repository import DailyMetricsRepository

pytestmark = pytest.mark.asyncio


async def test_upsert_workspace_metric_creates_then_updates(db_session):
    repo = DailyMetricsRepository(db_session)
    workspace_id = str(uuid.uuid4())
    day = date(2026, 5, 1)

    await repo.upsert_workspace_metric(workspace_id=workspace_id, metric_date=day, metric_name="messages_sent", value=10)
    await repo.upsert_workspace_metric(workspace_id=workspace_id, metric_date=day, metric_name="messages_sent", value=25)

    rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["messages_sent"], date_from=day, date_to=day
    )
    assert len(rows) == 1  # upsert, not a second row
    assert float(rows[0].value) == 25


async def test_upsert_platform_metric_creates_then_updates(db_session):
    repo = DailyMetricsRepository(db_session)
    day = date(2026, 5, 1)

    await repo.upsert_platform_metric(metric_date=day, metric_name="mrr", value=100000)
    await repo.upsert_platform_metric(metric_date=day, metric_name="mrr", value=150000)

    rows = await repo.get_platform_metrics(metric_names=["mrr"], date_from=day, date_to=day)
    assert len(rows) == 1
    assert float(rows[0].value) == 150000


async def test_workspace_metrics_scoped_by_channel_account(db_session):
    repo = DailyMetricsRepository(db_session)
    workspace_id = str(uuid.uuid4())
    day = date(2026, 5, 1)
    account_a, account_b = str(uuid.uuid4()), str(uuid.uuid4())

    await repo.upsert_workspace_metric(
        workspace_id=workspace_id, metric_date=day, metric_name="messages_sent", value=10,
        channel="instagram", channel_account_id=account_a,
    )
    await repo.upsert_workspace_metric(
        workspace_id=workspace_id, metric_date=day, metric_name="messages_sent", value=20,
        channel="instagram", channel_account_id=account_b,
    )

    all_rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["messages_sent"], date_from=day, date_to=day
    )
    account_a_rows = await repo.get_workspace_metrics(
        workspace_id=workspace_id, metric_names=["messages_sent"], date_from=day, date_to=day, channel_account_id=account_a
    )

    assert len(all_rows) == 2
    assert len(account_a_rows) == 1
    assert float(account_a_rows[0].value) == 10


async def test_count_distinct_active_workspaces_does_not_double_count_returning_users(db_session):
    """The exact scenario from the user's own review: 100 DAU Monday, 100
    DAU Tuesday, 80 of them the same people -> WAU must be 120, not 200."""
    repo = DailyMetricsRepository(db_session)
    monday, tuesday = date(2026, 6, 1), date(2026, 6, 2)
    # Counts are measured RELATIVE to rows already committed on these dates by
    # other suites (test_aggregation_worker commits on random dates in
    # 2020–2029 and can land here). New workspaces are fresh UUIDs, so the
    # expected increments below are exact.
    base_mon = await repo.count_distinct_active_workspaces(date_from=monday, date_to=monday)
    base_tue = await repo.count_distinct_active_workspaces(date_from=tuesday, date_to=tuesday)
    base_wau = await repo.count_distinct_active_workspaces(date_from=monday, date_to=tuesday)

    overlapping = [str(uuid.uuid4()) for _ in range(80)]
    monday_only = [str(uuid.uuid4()) for _ in range(20)]
    tuesday_only = [str(uuid.uuid4()) for _ in range(20)]

    for ws in overlapping:
        await repo.upsert_active_entity(activity_date=monday, workspace_id=ws, activity_type="user.logged_in")
        await repo.upsert_active_entity(activity_date=tuesday, workspace_id=ws, activity_type="user.logged_in")
    for ws in monday_only:
        await repo.upsert_active_entity(activity_date=monday, workspace_id=ws, activity_type="user.logged_in")
    for ws in tuesday_only:
        await repo.upsert_active_entity(activity_date=tuesday, workspace_id=ws, activity_type="user.logged_in")

    dau_monday = await repo.count_distinct_active_workspaces(date_from=monday, date_to=monday)
    dau_tuesday = await repo.count_distinct_active_workspaces(date_from=tuesday, date_to=tuesday)
    wau = await repo.count_distinct_active_workspaces(date_from=monday, date_to=tuesday)

    assert dau_monday - base_mon == 100
    assert dau_tuesday - base_tue == 100
    assert wau - base_wau == 120  # NOT 200
    assert wau - base_wau != (dau_monday - base_mon) + (dau_tuesday - base_tue)


async def test_upsert_active_entity_same_identity_twice_is_noop(db_session):
    repo = DailyMetricsRepository(db_session)
    workspace_id = str(uuid.uuid4())
    day = date(2026, 6, 1)
    base = await repo.count_distinct_active_workspaces(date_from=day, date_to=day)  # see the WAU test

    await repo.upsert_active_entity(activity_date=day, workspace_id=workspace_id, activity_type="dm.sent")
    await repo.upsert_active_entity(activity_date=day, workspace_id=workspace_id, activity_type="dm.sent")

    count = await repo.count_distinct_active_workspaces(date_from=day, date_to=day)
    assert count - base == 1


async def test_delete_active_entities_for_date_clears_only_that_date(db_session):
    repo = DailyMetricsRepository(db_session)
    day_a, day_b = date(2026, 6, 1), date(2026, 6, 2)
    ws_a, ws_b = str(uuid.uuid4()), str(uuid.uuid4())
    base_b = await repo.count_distinct_active_workspaces(date_from=day_b, date_to=day_b)  # see the WAU test

    await repo.upsert_active_entity(activity_date=day_a, workspace_id=ws_a, activity_type="dm.sent")
    await repo.upsert_active_entity(activity_date=day_b, workspace_id=ws_b, activity_type="dm.sent")

    await repo.delete_active_entities_for_date(day_a)

    assert await repo.count_distinct_active_workspaces(date_from=day_a, date_to=day_a) == 0  # whole date cleared
    assert await repo.count_distinct_active_workspaces(date_from=day_b, date_to=day_b) - base_b == 1  # untouched
