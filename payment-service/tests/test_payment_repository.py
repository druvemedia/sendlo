"""Integration tests for `PaymentRepository`."""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.enums import BillingInterval, PaymentStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository

pytestmark = pytest.mark.asyncio

# Super Admin Control Plane project, Part J3's summary methods query the
# whole table with no user/plan scope — run against the shared dev DB (see
# `test_subscription_repository.py`'s note on table-wide queries). A fixed
# date safely in the past, nowhere near any other test's `now()`-based
# timestamps, keeps these assertions exact-value instead of delta-based.
_SUMMARY_DAY = date(2020, 6, 15)
_SUMMARY_AT = datetime(2020, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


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


# ----------------------------------------------------------------------
# Revenue summary (Super Admin Control Plane project, Part J3).
# ----------------------------------------------------------------------
async def test_sum_captured_in_range_includes_captured_and_refunded_not_failed(db_session):
    """Gross revenue must include REFUNDED rows (the money genuinely
    arrived in this period, per J2) and must exclude FAILED (no money ever
    moved) and CREATED (never even attempted)."""
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=500, currency="INR",
            status=PaymentStatus.CAPTURED, captured_at=_SUMMARY_AT,
        )
    )
    refunded = await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=300, currency="INR",
            status=PaymentStatus.REFUNDED, captured_at=_SUMMARY_AT,
        )
    )
    refunded.refunded_amount = 300
    refunded.refunded_at = _SUMMARY_AT
    await repo.save(refunded)
    await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=999999, currency="INR",
            status=PaymentStatus.FAILED, created_at=_SUMMARY_AT,
        )
    )
    await repo.create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, amount=999999, currency="INR", status=PaymentStatus.CREATED)
    )

    total, count = await repo.sum_captured_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)
    assert total == 800
    assert count == 2


async def test_sum_captured_in_range_excludes_outside_window(db_session):
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=500, currency="INR",
            status=PaymentStatus.CAPTURED, captured_at=_SUMMARY_AT - timedelta(days=5),
        )
    )

    total, count = await repo.sum_captured_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)
    assert count == 0
    assert total == 0


async def test_sum_refunded_in_range_excludes_null_refunded_amount(db_session):
    """A REFUNDED row predating the J2 migration has `refunded_amount IS
    NULL` — must be excluded from the sum entirely, not counted as zero
    (that distinction is the caller's `refund_data_complete_since`
    responsibility, not this method's), and must not raise."""
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    tracked = await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=300, currency="INR",
            status=PaymentStatus.REFUNDED, captured_at=_SUMMARY_AT,
        )
    )
    tracked.refunded_amount = 300
    tracked.refunded_at = _SUMMARY_AT
    await repo.save(tracked)
    untracked = await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=700, currency="INR",
            status=PaymentStatus.REFUNDED, captured_at=_SUMMARY_AT,
        )
    )
    assert untracked.refunded_amount is None  # pre-migration-shaped row, left untouched

    total, count = await repo.sum_refunded_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)
    assert total == 300
    assert count == 1


async def test_sum_failed_in_range(db_session):
    plan = await _make_plan(db_session)
    repo = PaymentRepository(db_session)
    await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=1200, currency="INR",
            status=PaymentStatus.FAILED, created_at=_SUMMARY_AT,
        )
    )
    await repo.create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, amount=500, currency="INR",
            status=PaymentStatus.CAPTURED, captured_at=_SUMMARY_AT,
        )
    )

    total, count = await repo.sum_failed_in_range(date_from=_SUMMARY_DAY, date_to=_SUMMARY_DAY)
    assert total == 1200
    assert count == 1
