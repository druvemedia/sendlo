"""Integration tests for `SubscriptionRepository`, including the DB-level
partial unique index enforcing one non-terminal subscription per user
(plan deviation #4)."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.enums import BillingInterval, SubscriptionStatus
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
