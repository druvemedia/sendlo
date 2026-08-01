"""`CheckoutVerifyService` — unit-level coverage for behavior the API tests
(`test_checkout_api.py`) don't exercise: re-verifying an already-verified
row is a safe no-op, not a second timestamp write."""

import hashlib
import hmac
import uuid

import pytest

from app.core.config import Settings
from app.models.enums import PaymentStatus
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.checkout import CheckoutVerifyRequest
from app.services.checkout_verify_service import CheckoutVerifyService

pytestmark = pytest.mark.asyncio


def _settings() -> Settings:
    return Settings(RAZORPAY_KEY_ID="k", RAZORPAY_KEY_SECRET="s")


def _sign(message: str) -> str:
    return hmac.new(b"s", message.encode(), hashlib.sha256).hexdigest()


async def test_reverifying_an_already_verified_payment_is_a_safe_no_op(db_session):
    plan = await PlanRepository(db_session).create(
        Plan(slug=f"p-{uuid.uuid4().hex[:8]}", name="P", amount=100, currency="INR", billing_interval="ONE_TIME")
    )
    user_id = uuid.uuid4()
    payment = await PaymentRepository(db_session).create(
        Payment(
            user_id=user_id, plan_id=plan.id, amount=100, currency="INR",
            provider_order_id="order_x", status=PaymentStatus.CREATED,
        )
    )
    service = CheckoutVerifyService(
        settings=_settings(),
        payment_repo=PaymentRepository(db_session),
        subscription_repo=SubscriptionRepository(db_session),
    )
    request = CheckoutVerifyRequest(
        razorpay_order_id="order_x", razorpay_payment_id="pay_x",
        razorpay_signature=_sign("order_x|pay_x"),
    )

    await service.verify(user_id=user_id, request=request)
    first_verified_at = payment.client_verified_at
    assert first_verified_at is not None

    await service.verify(user_id=user_id, request=request)
    assert payment.client_verified_at == first_verified_at  # unchanged, not re-stamped
