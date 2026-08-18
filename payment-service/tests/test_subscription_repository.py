"""Integration tests for `SubscriptionRepository`, including the DB-level
partial unique index enforcing one non-terminal subscription per user
(plan deviation #4)."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.enums import BillingInterval, RenewalMode, SubscriptionStatus
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from sendlo_shared.utils import utcnow

pytestmark = pytest.mark.asyncio


async def _make_plan(db_session) -> Plan:
    plan = Plan(
        slug=f"plan-{uuid.uuid4().hex[:12]}",
        name="Test Plan",
        amount=10000,
        currency="INR",
        billing_interval=BillingInterval.MONTHLY,
        trial_days=0,
    )
    return await PlanRepository(db_session).create(plan)


def _sub(*, user_id: uuid.UUID, plan_id: uuid.UUID, **overrides) -> Subscription:
    defaults = dict(user_id=user_id, plan_id=plan_id, status=SubscriptionStatus.PENDING)
    defaults.update(overrides)
    return Subscription(**defaults)


async def test_create_and_get_by_id(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    sub = await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id))

    fetched = await repo.get_by_id(sub.id)
    assert fetched is not None
    assert fetched.status == SubscriptionStatus.PENDING


async def test_get_by_provider_subscription_id(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    sub = await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc123"))

    fetched = await repo.get_by_provider_subscription_id("sub_abc123")
    assert fetched is not None
    assert fetched.id == sub.id


async def test_get_active_for_user_excludes_terminal(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    user_id = uuid.uuid4()
    await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.CANCELLED))

    assert await repo.get_active_for_user(user_id) is None

    active = await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE))
    fetched = await repo.get_active_for_user(active.user_id)
    assert fetched is not None
    assert fetched.id == active.id


async def test_get_latest_for_user_returns_most_recent_regardless_of_status(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    user_id = uuid.uuid4()
    await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.CANCELLED))

    latest = await repo.get_latest_for_user(user_id)
    assert latest is not None
    assert latest.status == SubscriptionStatus.CANCELLED


async def test_one_non_terminal_subscription_per_user_enforced_at_db_level(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    user_id = uuid.uuid4()
    await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.TRIAL))

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE))


async def test_a_second_terminal_subscription_for_same_user_is_allowed(db_session):
    """Terminal subscriptions (CANCELLED/EXPIRED) don't count toward the
    one-non-terminal-subscription-per-user constraint — a user can have
    subscribed, cancelled, and re-subscribed."""
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    user_id = uuid.uuid4()
    await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.CANCELLED))

    second = await repo.create(_sub(user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.PENDING))
    assert second is not None


async def test_list_stuck_for_reconciliation(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    stuck = await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING))

    future_cutoff = utcnow() + timedelta(minutes=1)
    stuck_ids = {s.id for s in await repo.list_stuck_for_reconciliation(older_than=future_cutoff)}
    assert stuck.id in stuck_ids

    past_cutoff = utcnow() - timedelta(hours=1)
    assert stuck.id not in {s.id for s in await repo.list_stuck_for_reconciliation(older_than=past_cutoff)}


async def test_list_stuck_for_reconciliation_excludes_manual_rows(db_session):
    """Payment Service 2.0: a MANUAL row's `provider_subscription_id` is
    always NULL — this sweep calls Razorpay's `fetch_subscription` on
    every row it returns, which would 4xx for a MANUAL row and (with no
    per-item error handling in the sweep loop) break reconciliation for
    every other AUTO row in the same batch. Must be excluded here, not
    filtered later."""
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    stuck_auto = await repo.create(
        _sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, provider_subscription_id="sub_x")
    )
    stuck_manual = await repo.create(
        _sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL)
    )

    future_cutoff = utcnow() + timedelta(minutes=1)
    stuck_ids = {s.id for s in await repo.list_stuck_for_reconciliation(older_than=future_cutoff)}
    assert stuck_auto.id in stuck_ids
    assert stuck_manual.id not in stuck_ids


async def test_list_manual_pending_abandoned(db_session):
    """Table-wide query against the shared dev DB — other committed test
    runs (e2e/worker tests, which don't use the rollback fixture) can leave
    their own MANUAL PENDING rows behind, so this asserts membership, not
    exact set equality (same convention as `test_list_stuck_for_reconciliation`)."""
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    abandoned = await repo.create(
        _sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, renewal_mode=RenewalMode.MANUAL)
    )
    # A MANUAL row that's already ACTIVE, or an AUTO row that's PENDING,
    # must never show up here.
    active_manual = await repo.create(
        _sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL)
    )
    pending_auto = await repo.create(
        _sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PENDING, provider_subscription_id="sub_y")
    )

    future_cutoff = utcnow() + timedelta(minutes=1)
    abandoned_ids = {s.id for s in await repo.list_manual_pending_abandoned(older_than=future_cutoff)}
    assert abandoned.id in abandoned_ids
    assert active_manual.id not in abandoned_ids
    assert pending_auto.id not in abandoned_ids

    past_cutoff = utcnow() - timedelta(hours=1)
    assert abandoned.id not in {s.id for s in await repo.list_manual_pending_abandoned(older_than=past_cutoff)}


async def test_list_manual_active_period_ended(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()
    ended = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            current_period_end=now - timedelta(minutes=1),
        )
    )
    not_yet_ended = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            current_period_end=now + timedelta(days=1),
        )
    )
    auto_ended = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, provider_subscription_id="sub_auto_end",
            current_period_end=now - timedelta(minutes=1),
        )
    )

    ended_ids = {s.id for s in await repo.list_manual_active_period_ended(now=now)}
    assert ended.id in ended_ids
    assert not_yet_ended.id not in ended_ids
    assert auto_ended.id not in ended_ids  # AUTO excluded even though its period also ended


async def test_list_manual_grace_expired(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()
    expired = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE, renewal_mode=RenewalMode.MANUAL,
            grace_until=now - timedelta(minutes=1),
        )
    )
    still_in_grace = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE, renewal_mode=RenewalMode.MANUAL,
            grace_until=now + timedelta(days=1),
        )
    )
    auto_past_due_expired = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE, provider_subscription_id="sub_auto_grace",
            grace_until=now - timedelta(minutes=1),
        )
    )

    expired_ids = {s.id for s in await repo.list_manual_grace_expired(now=now)}
    assert expired.id in expired_ids
    assert still_in_grace.id not in expired_ids
    assert auto_past_due_expired.id not in expired_ids  # AUTO never locally force-expired


async def test_list_auto_plan_change_due(db_session):
    plan = await _make_plan(db_session)
    other_plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()
    due = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id="sub_change_due", pending_plan_id=other_plan.id,
            current_period_end=now - timedelta(minutes=1),
        )
    )
    not_yet_due = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id="sub_change_future", pending_plan_id=other_plan.id,
            current_period_end=now + timedelta(days=1),
        )
    )
    no_pending_change = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            provider_subscription_id="sub_no_change", current_period_end=now - timedelta(minutes=1),
        )
    )
    manual_due = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE, renewal_mode=RenewalMode.MANUAL,
            pending_plan_id=other_plan.id, current_period_end=now - timedelta(minutes=1),
        )
    )

    due_ids = {s.id for s in await repo.list_auto_plan_change_due(now=now)}
    assert due.id in due_ids
    assert not_yet_due.id not in due_ids
    assert no_pending_change.id not in due_ids
    assert manual_due.id not in due_ids  # MANUAL applies its pending change at renewal-capture time, not this sweep


async def test_count_by_status_includes_every_enum_value_and_reflects_created_rows(db_session):
    """Super Admin Control Plane project, Part J3. Table-wide, no date
    scope possible — asserts by delta (before/after), same convention as
    `test_list_manual_pending_abandoned`'s handling of the shared dev DB,
    rather than exact platform-wide totals which other test runs could
    also be contributing to."""
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)

    before = await repo.count_by_status()
    # Every enum value must be present even before any row of that status
    # exists in this test run.
    assert set(before.keys()) == {s.value for s in SubscriptionStatus}

    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.TRIAL))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.CANCELLED))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.EXPIRED))

    after = await repo.count_by_status()
    assert after["ACTIVE"] - before["ACTIVE"] == 2
    assert after["TRIAL"] - before["TRIAL"] == 1
    assert after["PAST_DUE"] - before["PAST_DUE"] == 1
    assert after["CANCELLED"] - before["CANCELLED"] == 1
    assert after["EXPIRED"] - before["EXPIRED"] == 1


async def test_list_pending_cancellation_due(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()
    due = await repo.create(
        _sub(
            user_id=uuid.uuid4(),
            plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE,
            cancel_at_period_end=True,
            current_period_end=now - timedelta(minutes=1),
        )
    )
    not_yet_due = await repo.create(
        _sub(
            user_id=uuid.uuid4(),
            plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE,
            cancel_at_period_end=True,
            current_period_end=now + timedelta(days=1),
        )
    )

    due_ids = {s.id for s in await repo.list_pending_cancellation_due(now=now)}
    assert due.id in due_ids
    assert not_yet_due.id not in due_ids


async def test_list_expiring_within_matches_the_window(db_session):
    """Notification Platform project, Gate 6 — the one query this method
    exists for: subscriptions whose `current_period_end` falls strictly
    inside `[start, end)`, unlike every other repository method here which
    matches an already-passed cutoff."""
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()

    inside_window = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            current_period_end=now + timedelta(days=2),
        )
    )
    too_far_out = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            current_period_end=now + timedelta(days=30),
        )
    )
    already_past = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
            current_period_end=now - timedelta(days=1),
        )
    )

    hits = await repo.list_expiring_within(
        start=now, end=now + timedelta(days=3), statuses=(SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL)
    )
    hit_ids = {s.id for s in hits}

    assert inside_window.id in hit_ids
    assert too_far_out.id not in hit_ids
    assert already_past.id not in hit_ids


async def test_list_expiring_within_excludes_other_statuses(db_session):
    plan = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    now = utcnow()

    past_due = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.PAST_DUE,
            current_period_end=now + timedelta(days=1),
        )
    )
    trial_ending = await repo.create(
        _sub(
            user_id=uuid.uuid4(), plan_id=plan.id, status=SubscriptionStatus.TRIAL,
            current_period_end=now + timedelta(days=1),
        )
    )

    hits = await repo.list_expiring_within(
        start=now, end=now + timedelta(days=3), statuses=(SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL)
    )
    hit_ids = {s.id for s in hits}

    assert past_due.id not in hit_ids
    assert trial_ending.id in hit_ids


async def test_list_page_filters_by_plan_id(db_session):
    """Notification Platform project, Gate 7: the manual-campaign audience
    resolver's own "everyone on plan X" filter — additive, server-side,
    so admin-service never has to page through the entire subscriptions
    table client-side to answer it."""
    plan_a = await _make_plan(db_session)
    plan_b = await _make_plan(db_session)
    repo = SubscriptionRepository(db_session)
    on_a = await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan_a.id, status=SubscriptionStatus.ACTIVE))
    await repo.create(_sub(user_id=uuid.uuid4(), plan_id=plan_b.id, status=SubscriptionStatus.ACTIVE))

    items, total = await repo.list_page(offset=0, limit=100, plan_id=plan_a.id)

    assert all(s.plan_id == plan_a.id for s in items)
    assert on_a.id in {s.id for s in items}
