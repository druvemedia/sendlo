"""End-to-end tests for the aggregation worker, against real Postgres —
`aggregate_day` reads real `raw_events` rows and writes real
`daily_workspace_metrics`/`daily_platform_metrics`/`daily_active_entities`
rows. Uses real, committed sessions (`database.session_scope()`), not the
rollback-isolated `db_session` fixture, since `daily_platform_metrics` is
recomputed by scanning ALL of a given date's `raw_events` platform-wide —
each test uses its own randomized date (`_random_day`) so two test
functions' platform-level contributions never land on the same day and get
summed together (same contamination risk this codebase has hit before with
shared literal identifiers — see `test_profile_refresh_worker.py`'s own
isolation fixture for precedent).

Priority coverage matches the user's own review of the approved plan:
DAU/WAU/MAU must never double-count a returning workspace, and MRR must be
computed from each event's own billing-fact snapshot, never from "today's"
plan price.
"""

import random
import uuid
from datetime import date, timedelta

import pytest

from app.db.session import database
from app.models.raw_event import RawEvent
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.repositories.raw_event_repository import RawEventRepository
from app.services.event_mapper import map_event
from app.workers.aggregation_worker import _monthly_amount, aggregate_day
from sendlo_shared.event_bus import (
    AutomationMatchedEvent,
    DMSentEvent,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    UserLoggedInEvent,
    WorkflowCompletedEvent,
)
from sendlo_shared.utils import utcnow

pytestmark = pytest.mark.asyncio


def _random_day() -> date:
    return date(2020, 1, 1) + timedelta(days=random.randint(0, 3650))


async def _insert(event, *, occurred_at=None) -> None:
    if occurred_at is not None:
        event.occurred_at = occurred_at
    async with database.session_scope() as session:
        await RawEventRepository(session).record(event, map_event(event))


async def test_messages_sent_and_automation_executions_counted_per_workspace():
    from datetime import datetime, timezone

    day = _random_day()
    workspace_id = str(uuid.uuid4())
    account_id = str(uuid.uuid4())
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)

    await _insert(
        DMSentEvent(
            automation_id=str(uuid.uuid4()), user_id=workspace_id, instagram_account_id=account_id,
            recipient_id="r1", delivery_id="d1", success=True,
        ),
        occurred_at=occurred_at,
    )
    await _insert(
        AutomationMatchedEvent(
            automation_id=str(uuid.uuid4()), user_id=workspace_id, instagram_account_id=account_id,
            comment_id="c1", recipient_id="r1", matched_keyword="hi", message="hello", comment_created_at=utcnow(),
        ),
        occurred_at=occurred_at,
    )

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))

    async with database.session_scope() as session:
        repo = DailyMetricsRepository(session)
        rows = await repo.get_workspace_metrics(
            workspace_id=workspace_id, metric_names=["messages_sent", "automation_executions"],
            date_from=day, date_to=day,
        )

    values = {r.metric_name: float(r.value) for r in rows}
    assert values["messages_sent"] == 1
    assert values["automation_executions"] == 1


async def test_workflow_completions_and_failures_split_by_status():
    from datetime import datetime, timezone

    day = _random_day()
    workspace_id = str(uuid.uuid4())
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    common = dict(
        automation_id=str(uuid.uuid4()), user_id=workspace_id, workflow_id=str(uuid.uuid4()), workflow_version=1,
        completed_at=occurred_at,
    )

    await _insert(WorkflowCompletedEvent(workflow_execution_id=str(uuid.uuid4()), status="COMPLETED", **common), occurred_at=occurred_at)
    await _insert(WorkflowCompletedEvent(workflow_execution_id=str(uuid.uuid4()), status="COMPLETED", **common), occurred_at=occurred_at)
    await _insert(WorkflowCompletedEvent(workflow_execution_id=str(uuid.uuid4()), status="FAILED", **common), occurred_at=occurred_at)

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))

    async with database.session_scope() as session:
        rows = await DailyMetricsRepository(session).get_workspace_metrics(
            workspace_id=workspace_id, metric_names=["workflow_completions", "workflow_failures"],
            date_from=day, date_to=day,
        )
    values = {r.metric_name: float(r.value) for r in rows}
    assert values["workflow_completions"] == 2
    assert values["workflow_failures"] == 1


async def test_dau_wau_not_double_counted_across_two_aggregated_days():
    """The exact scenario the user flagged in review: overlapping active
    workspaces across two days must not sum to a double-counted WAU."""
    from datetime import datetime, timezone

    day1 = _random_day()
    day2 = day1 + timedelta(days=1)
    occurred_at_1 = datetime.combine(day1, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    occurred_at_2 = datetime.combine(day2, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)

    overlapping = [str(uuid.uuid4()) for _ in range(5)]
    day1_only = [str(uuid.uuid4()) for _ in range(3)]
    day2_only = [str(uuid.uuid4()) for _ in range(2)]

    for ws in overlapping:
        await _insert(UserLoggedInEvent(user_id=ws, session_id=str(uuid.uuid4())), occurred_at=occurred_at_1)
        await _insert(UserLoggedInEvent(user_id=ws, session_id=str(uuid.uuid4())), occurred_at=occurred_at_2)
    for ws in day1_only:
        await _insert(UserLoggedInEvent(user_id=ws, session_id=str(uuid.uuid4())), occurred_at=occurred_at_1)
    for ws in day2_only:
        await _insert(UserLoggedInEvent(user_id=ws, session_id=str(uuid.uuid4())), occurred_at=occurred_at_2)

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day1, raw_repo=raw_repo, metrics_repo=metrics_repo)
        await aggregate_day(day2, raw_repo=raw_repo, metrics_repo=metrics_repo)

    async with database.session_scope() as session:
        repo = DailyMetricsRepository(session)
        dau1 = await repo.count_distinct_active_workspaces(date_from=day1, date_to=day1)
        dau2 = await repo.count_distinct_active_workspaces(date_from=day2, date_to=day2)
        wau = await repo.count_distinct_active_workspaces(date_from=day1, date_to=day2)

    assert dau1 == 8
    assert dau2 == 7
    assert wau == 10  # 5 overlapping + 3 + 2, NOT 8 + 7 = 15
    assert wau != dau1 + dau2


async def test_mrr_uses_billing_snapshot_on_event_not_current_plan():
    """A subscription's contribution to a past day's MRR must come from
    that event's own amount/billing_interval, not whatever the Plan table
    says today (the historical-MRR requirement from the approved plan).

    Asserts a DELTA (before vs. after inserting this test's own event),
    not an absolute value: `_aggregate_mrr` deliberately scans ALL
    subscription history up to the cutoff (correct — that's what real MRR
    requires), which makes it a cumulative, platform-wide query that
    other tests' data legitimately contributes to too. A delta is correct
    regardless of what else has ever been inserted for this day.
    """
    from datetime import datetime, timezone

    day = _random_day()
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    user_id, sub_id, plan_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        before_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr", "arr", "paid_subscribers"], date_from=day, date_to=day
        )
    before = {r.metric_name: float(r.value) for r in before_rows}

    await _insert(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=plan_id, previous_status="PENDING",
            plan_name="Pro (legacy price)", billing_interval="MONTHLY", amount=50000, currency="INR",
            renewal_mode="AUTO",
        ),
        occurred_at=occurred_at,
    )

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        after_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr", "arr", "paid_subscribers"], date_from=day, date_to=day
        )
    after = {r.metric_name: float(r.value) for r in after_rows}

    assert after["mrr"] - before.get("mrr", 0) == 500  # 50,000 paise -> ₹500
    assert after["arr"] - before.get("arr", 0) == 6000  # ₹500 * 12
    assert after["paid_subscribers"] - before.get("paid_subscribers", 0) == 1


async def test_yearly_plan_normalized_to_monthly_for_mrr():
    from datetime import datetime, timezone

    day = _random_day()
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    user_id, sub_id = str(uuid.uuid4()), str(uuid.uuid4())

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        before_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr"], date_from=day, date_to=day
        )
    before_mrr = float(before_rows[0].value) if before_rows else 0.0

    await _insert(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=str(uuid.uuid4()), previous_status="PENDING",
            plan_name="Yearly Pro", billing_interval="YEARLY", amount=1200000, currency="INR", renewal_mode="AUTO",
        ),
        occurred_at=occurred_at,
    )

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr"], date_from=day, date_to=day
        )
    assert float(rows[0].value) - before_mrr == 1000  # 1,200,000 paise / 12 / 100 -> ₹1,000


async def test_new_mrr_and_churned_mrr_across_activation_and_cancellation():
    from datetime import datetime, timezone

    day1 = _random_day()
    day2 = day1 + timedelta(days=1)
    occurred_at_1 = datetime.combine(day1, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    occurred_at_2 = datetime.combine(day2, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    user_id, sub_id, plan_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day1, raw_repo=raw_repo, metrics_repo=metrics_repo)
        await aggregate_day(day2, raw_repo=raw_repo, metrics_repo=metrics_repo)
    async with database.session_scope() as session:
        repo = DailyMetricsRepository(session)
        before_day1 = await repo.get_platform_metrics(metric_names=["mrr", "new_mrr"], date_from=day1, date_to=day1)
        before_day2 = await repo.get_platform_metrics(metric_names=["mrr", "churned_mrr"], date_from=day2, date_to=day2)
    before_day1_v = {r.metric_name: float(r.value) for r in before_day1}
    before_day2_v = {r.metric_name: float(r.value) for r in before_day2}

    await _insert(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=plan_id, previous_status="PENDING",
            plan_name="Pro", billing_interval="MONTHLY", amount=75000, currency="INR", renewal_mode="AUTO",
        ),
        occurred_at=occurred_at_1,
    )
    await _insert(
        SubscriptionCancelledEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=plan_id, cancelled_at=occurred_at_2,
            previous_status="ACTIVE", plan_name="Pro", billing_interval="MONTHLY", amount=75000,
            currency="INR", renewal_mode="AUTO",
        ),
        occurred_at=occurred_at_2,
    )

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day1, raw_repo=raw_repo, metrics_repo=metrics_repo)
        await aggregate_day(day2, raw_repo=raw_repo, metrics_repo=metrics_repo)

    async with database.session_scope() as session:
        repo = DailyMetricsRepository(session)
        day1_rows = await repo.get_platform_metrics(metric_names=["mrr", "new_mrr"], date_from=day1, date_to=day1)
        day2_rows = await repo.get_platform_metrics(metric_names=["mrr", "churned_mrr"], date_from=day2, date_to=day2)

    day1_values = {r.metric_name: float(r.value) for r in day1_rows}
    day2_values = {r.metric_name: float(r.value) for r in day2_rows}

    assert day1_values["mrr"] - before_day1_v.get("mrr", 0) == 750  # 75,000 paise -> ₹750
    assert day1_values["new_mrr"] - before_day1_v.get("new_mrr", 0) == 750
    assert day2_values["mrr"] - before_day2_v.get("mrr", 0) == 0  # cancelled the same day it was added — net zero
    assert day2_values["churned_mrr"] - before_day2_v.get("churned_mrr", 0) == 750


async def test_aggregate_day_is_idempotent_on_rerun():
    from datetime import datetime, timezone

    day = _random_day()
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    workspace_id = str(uuid.uuid4())

    await _insert(
        DMSentEvent(
            automation_id=str(uuid.uuid4()), user_id=workspace_id, instagram_account_id=str(uuid.uuid4()),
            recipient_id="r1", delivery_id="d1", success=True,
        ),
        occurred_at=occurred_at,
    )

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day, raw_repo=raw_repo, metrics_repo=metrics_repo)
        await aggregate_day(day, raw_repo=raw_repo, metrics_repo=metrics_repo)  # rerun

    async with database.session_scope() as session:
        rows = await DailyMetricsRepository(session).get_workspace_metrics(
            workspace_id=workspace_id, metric_names=["messages_sent"], date_from=day, date_to=day
        )
    assert float(rows[0].value) == 1  # not 2 — recompute-and-upsert, not additive


# ----------------------------------------------------------------------
# Currency-unit regression coverage (docs/MRR_ARR_CALCULATION_AUDIT.md).
# `event.properties["amount"]` is paise (payment-service's `Plan.amount`
# unit) — `_monthly_amount` must convert to rupees exactly once. These
# pure-function tests need no DB; the `aggregate_day` tests below confirm
# the conversion actually lands in the persisted mrr/arr/arpu/new_mrr/
# churned_mrr/net_new_mrr rows the dashboard reads.
# ----------------------------------------------------------------------


def _lifecycle_event(*, amount: int, billing_interval: str = "MONTHLY") -> RawEvent:
    return RawEvent(properties={"amount": amount, "billing_interval": billing_interval})


def test_monthly_amount_converts_500_paise_to_5_rupees_monthly():
    assert _monthly_amount(_lifecycle_event(amount=500)) == 5.0


def test_monthly_amount_converts_yearly_paise_to_monthly_rupees():
    # ₹1,200/year (120,000 paise) -> ₹100/month
    assert _monthly_amount(_lifecycle_event(amount=120_000, billing_interval="YEARLY")) == 100.0


def test_monthly_amount_zero_amount_stays_zero():
    assert _monthly_amount(_lifecycle_event(amount=0)) == 0.0


def test_monthly_amount_converts_larger_plan_amount():
    # ₹9,999/month plan (999,900 paise)
    assert _monthly_amount(_lifecycle_event(amount=999_900)) == 9999.0


def test_monthly_amount_returns_none_when_billing_fact_fields_missing():
    assert _monthly_amount(RawEvent(properties={})) is None


async def test_mrr_arr_arpu_correct_for_five_rupee_starter_plan():
    """The exact scenario from docs/MRR_ARR_CALCULATION_AUDIT.md: one ₹5/month
    subscription (500 paise, matching payment-service's Plan.amount unit)
    must produce MRR ₹5, ARR ₹60, and a correctly-converted ARPU — not the
    previously-observed MRR ₹500 / ARR ₹6,000 (100x paise-as-rupees bug)."""
    from datetime import datetime, timezone

    day = _random_day()
    occurred_at = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    user_id, sub_id, plan_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        before_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr", "arr", "arpu", "paid_subscribers"], date_from=day, date_to=day
        )
    before = {r.metric_name: float(r.value) for r in before_rows}

    await _insert(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=plan_id, previous_status="PENDING",
            plan_name="Starter", billing_interval="MONTHLY", amount=500, currency="INR", renewal_mode="AUTO",
        ),
        occurred_at=occurred_at,
    )

    async with database.session_scope() as session:
        await aggregate_day(day, raw_repo=RawEventRepository(session), metrics_repo=DailyMetricsRepository(session))
    async with database.session_scope() as session:
        after_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["mrr", "arr", "arpu", "paid_subscribers"], date_from=day, date_to=day
        )
    after = {r.metric_name: float(r.value) for r in after_rows}

    assert after["mrr"] - before.get("mrr", 0) == 5  # not 500
    assert after["arr"] - before.get("arr", 0) == 60  # not 6,000
    assert after["paid_subscribers"] - before.get("paid_subscribers", 0) == 1
    # ARPU is a platform-wide ratio (mrr / paid_subscribers), not attributable
    # to one subscription in isolation when other tests' subs coexist on the
    # same day — assert it's internally consistent with the metrics above.
    # (approx: the stored value is rounded to 4 decimal places in Postgres,
    # so an exact-division comparison can differ in the last digit.)
    assert after["arpu"] == pytest.approx(after["mrr"] / after["paid_subscribers"], abs=1e-3)


async def test_net_new_mrr_reflects_converted_new_and_churned_mrr():
    """net_new_mrr = new_mrr - churned_mrr, both already rupee-converted —
    confirms the derived metric doesn't reintroduce the paise scale."""
    from datetime import datetime, timezone

    day1 = _random_day()
    day2 = day1 + timedelta(days=1)
    occurred_at_1 = datetime.combine(day1, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    occurred_at_2 = datetime.combine(day2, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10)
    user_id, sub_id, plan_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day1, raw_repo=raw_repo, metrics_repo=metrics_repo)
    async with database.session_scope() as session:
        before_day1 = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["new_mrr", "churned_mrr", "net_new_mrr"], date_from=day1, date_to=day1
        )
    before_day1_v = {r.metric_name: float(r.value) for r in before_day1}

    await _insert(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=plan_id, previous_status="PENDING",
            plan_name="Starter", billing_interval="MONTHLY", amount=500, currency="INR", renewal_mode="AUTO",
        ),
        occurred_at=occurred_at_1,
    )

    async with database.session_scope() as session:
        raw_repo, metrics_repo = RawEventRepository(session), DailyMetricsRepository(session)
        await aggregate_day(day1, raw_repo=raw_repo, metrics_repo=metrics_repo)
        await aggregate_day(day2, raw_repo=raw_repo, metrics_repo=metrics_repo)

    async with database.session_scope() as session:
        day1_rows = await DailyMetricsRepository(session).get_platform_metrics(
            metric_names=["new_mrr", "net_new_mrr"], date_from=day1, date_to=day1
        )
    day1_values = {r.metric_name: float(r.value) for r in day1_rows}

    assert day1_values["new_mrr"] - before_day1_v.get("new_mrr", 0) == 5  # ₹5, not 500 paise
    assert day1_values["net_new_mrr"] - before_day1_v.get("net_new_mrr", 0) == 5
