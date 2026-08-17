"""`PaymentService` — matching Razorpay webhook payloads to `Payment` rows,
ownership checks, and the one-time-vs-subscription record paths."""

import uuid

import pytest

from app.models.enums import BillingInterval, PaymentStatus, SubscriptionStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.services.exceptions import PaymentNotFound
from app.services.payment_service import PaymentService

pytestmark = pytest.mark.asyncio


def _captured_payload(*, order_id: str | None = None, payment_id: str = "pay_abc", amount: int = 100) -> dict:
    entity = {"id": payment_id, "amount": amount, "currency": "INR", "method": "card"}
    if order_id:
        entity["order_id"] = order_id
    return {"event": "payment.captured", "payload": {"payment": {"entity": entity}}}


def _failed_payload(*, order_id: str, error_code: str = "BAD_REQUEST_ERROR") -> dict:
    return {
        "event": "payment.failed",
        "payload": {"payment": {"entity": {"order_id": order_id, "error_code": error_code, "error_description": "failed"}}},
    }


async def _make_plan(db_session) -> Plan:
    return await PlanRepository(db_session).create(
        Plan(slug=f"p-{uuid.uuid4().hex[:8]}", name="Plan", amount=100, currency="INR", billing_interval=BillingInterval.ONE_TIME)
    )


def _make_service(db_session) -> PaymentService:
    return PaymentService(payment_repo=PaymentRepository(db_session), audit_log_repo=AuditLogRepository(db_session))


async def test_record_captured_matches_by_order_id(db_session):
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, provider_order_id="order_abc", amount=100, currency="INR")
    )
    service = _make_service(db_session)

    event = await service.record_captured(payload=_captured_payload(order_id="order_abc"))

    assert event is not None
    assert payment.status == PaymentStatus.CAPTURED
    assert payment.provider_payment_id == "pay_abc"
    assert event.payment_id == str(payment.id)


async def test_record_captured_with_no_matching_order_is_safe_no_op(db_session):
    """A subscription-cycle charge's `payment.captured` webhook has no
    pre-existing `provider_order_id` row — `record_subscription_charge`
    handles that path instead."""
    service = _make_service(db_session)
    event = await service.record_captured(payload=_captured_payload(order_id="order_never_created"))
    assert event is None


async def test_record_failed_matches_by_order_id_and_sets_error(db_session):
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, provider_order_id="order_fail", amount=100, currency="INR")
    )
    service = _make_service(db_session)

    event = await service.record_failed(payload=_failed_payload(order_id="order_fail"))

    assert event is not None
    assert payment.status == PaymentStatus.FAILED
    assert payment.error_code == "BAD_REQUEST_ERROR"


async def test_record_subscription_charge_creates_new_payment_row(db_session):
    plan = await _make_plan(db_session)
    subscription = await SubscriptionRepository(db_session).create(
        Subscription(user_id=uuid.uuid4(), plan_id=plan.id, provider_subscription_id="sub_abc", status=SubscriptionStatus.ACTIVE)
    )
    service = _make_service(db_session)

    event = await service.record_subscription_charge(
        subscription=subscription, payload=_captured_payload(payment_id="pay_cycle2", amount=199900)
    )

    assert event.subscription_id == str(subscription.id)
    assert event.provider_order_id is None
    assert event.amount == 199900

    payments = await PaymentRepository(db_session).list_for_user(subscription.user_id)
    assert len(payments) == 1
    assert payments[0].provider_payment_id == "pay_cycle2"


async def test_get_payment_ownership_check_returns_not_found_for_other_user(db_session):
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(user_id=uuid.uuid4(), plan_id=plan.id, amount=100, currency="INR")
    )
    service = _make_service(db_session)

    with pytest.raises(PaymentNotFound):
        await service.get_payment(user_id=uuid.uuid4(), payment_id=payment.id)

    fetched = await service.get_payment(user_id=payment.user_id, payment_id=payment.id)
    assert fetched.id == payment.id


# ----------------------------------------------------------------------
# Payment Service 2.0, Phase 4 — refunds & disputes
# ----------------------------------------------------------------------


def _refund_payload(*, provider_payment_id: str, amount: int) -> dict:
    return {"event": "refund.processed", "payload": {"refund": {"entity": {"payment_id": provider_payment_id, "amount": amount}}}}


def _dispute_payload(*, provider_payment_id: str, reason_code: str = "goods_not_provided") -> dict:
    return {
        "event": "payment.dispute.created",
        "payload": {"dispute": {"entity": {"payment_id": provider_payment_id, "amount": 199900, "reason_code": reason_code}}},
    }


async def test_record_refunded_full_amount_matches_by_provider_payment_id(db_session):
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id="pay_refund_1",
            amount=100, currency="INR", status=PaymentStatus.CAPTURED,
        )
    )
    service = _make_service(db_session)

    event = await service.record_refunded(payload=_refund_payload(provider_payment_id="pay_refund_1", amount=100))

    assert event is not None
    assert event.is_partial is False
    assert payment.status == PaymentStatus.REFUNDED
    # Super Admin Control Plane project, Part J2 — the refund's amount and
    # timestamp must now be persisted on the row itself, not only visible
    # transiently via the event.
    assert payment.refunded_amount == 100
    assert payment.refunded_at is not None


async def test_record_refunded_partial_amount_flags_is_partial(db_session):
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id="pay_refund_2",
            amount=1000, currency="INR", status=PaymentStatus.CAPTURED,
        )
    )
    service = _make_service(db_session)

    event = await service.record_refunded(payload=_refund_payload(provider_payment_id="pay_refund_2", amount=400))

    assert event.is_partial is True
    assert event.amount == 400
    # Full Payment.status still flips to REFUNDED — this service does not
    # model "partially refunded" as a distinct status, only as an event flag.
    assert payment.status == PaymentStatus.REFUNDED
    # The persisted amount is the actual partial refund amount (400), not
    # the original payment's full amount (1000).
    assert payment.refunded_amount == 400
    assert payment.refunded_at is not None


async def test_record_refunded_with_no_matching_payment_is_safe_no_op(db_session):
    service = _make_service(db_session)
    event = await service.record_refunded(payload=_refund_payload(provider_payment_id="pay_never_existed", amount=100))
    assert event is None


async def test_record_disputed_does_not_change_payment_status(db_session):
    """A dispute is a claim, not a completed refund — recording only,
    see the module docstring and the plan's explicit decision not to
    auto-revoke anything on refund/dispute."""
    plan = await _make_plan(db_session)
    payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=uuid.uuid4(), plan_id=plan.id, provider_payment_id="pay_dispute_1",
            amount=199900, currency="INR", status=PaymentStatus.CAPTURED,
        )
    )
    service = _make_service(db_session)

    event = await service.record_disputed(payload=_dispute_payload(provider_payment_id="pay_dispute_1"))

    assert event is not None
    assert event.reason == "goods_not_provided"
    assert payment.status == PaymentStatus.CAPTURED  # unchanged


async def test_record_disputed_with_no_matching_payment_is_safe_no_op(db_session):
    service = _make_service(db_session)
    event = await service.record_disputed(payload=_dispute_payload(provider_payment_id="pay_never_existed"))
    assert event is None
