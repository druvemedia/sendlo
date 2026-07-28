"""Integration tests for `PaymentRepository`."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.enums import BillingInterval
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository

pytestmark = pytest.mark.asyncio


async def _make_plan(db_session) -> Plan:
    plan = Plan(
        slug=f"plan-{uuid.uuid4().hex[:12]}",
        name="Test Plan",
        amount=10000,
        currency="INR",
        billing_interval=BillingInterval.ONE_TIME,
        trial_days=0,
    )
    return await PlanRepository(db_session).create(plan)


async def test_create_and_get_by_provider_order_id(db_session):
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    payment = await repo.create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, provider_order_id="order_abc", amount=100, currency="INR")
    )

    fetched = await repo.get_by_provider_order_id("order_abc")
    assert fetched is not None
    assert fetched.id == payment.id


async def test_list_for_user_orders_newest_first(db_session):
    """`created_at` uses `server_default=func.now()`, which returns the same
    value for every statement within one transaction (unlike
    `clock_timestamp()`) — both rows would otherwise tie for "newest" since
    this whole test runs in a single transaction. Explicit timestamps
    sidestep that tie without changing production ordering behavior."""
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    first = await repo.create(
        Payment(user_id=user_id, plan_id=plan.id, amount=100, currency="INR", created_at=now - timedelta(seconds=1))
    )
    second = await repo.create(Payment(user_id=user_id, plan_id=plan.id, amount=200, currency="INR", created_at=now))

    payments = await repo.list_for_user(user_id)
    assert [p.id for p in payments] == [second.id, first.id]


async def test_provider_payment_id_unique_constraint(db_session):
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    await repo.create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id="pay_dup", amount=100, currency="INR")
    )

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await repo.create(
                Payment(
                    user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id="pay_dup", amount=100, currency="INR"
                )
            )


async def test_multiple_null_provider_payment_ids_are_allowed(db_session):
    """Every freshly `CREATED` one-time-checkout payment has no
    `provider_payment_id` yet — Postgres permits many NULLs under a plain
    unique constraint."""
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    first = await repo.create(Payment(user_id=uuid.uuid4(), plan_id=plan.id, amount=100, currency="INR"))
    second = await repo.create(Payment(user_id=uuid.uuid4(), plan_id=plan.id, amount=200, currency="INR"))
    assert first.provider_payment_id is None
    assert second.provider_payment_id is None
