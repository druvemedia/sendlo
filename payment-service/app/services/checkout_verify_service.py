"""Verifies Razorpay Checkout.js's own client-side `handler` callback
signature — a *different* HMAC construction from `signature.py`'s webhook
verification (that one signs the raw webhook body with
`razorpay_webhook_secret`; this one signs a small pipe-joined field string
with `razorpay_key_secret`, per Razorpay's documented checkout-verification
convention).

FLAGGED FOR LIVE VERIFICATION (see the plan's "Items Requiring Live
Verification" list) — the field concatenation below is Razorpay's
documented convention, not independently re-confirmed against a real
Checkout.js callback payload in this session. Confirm both constructions
against a real Razorpay test-mode checkout before trusting this in
production.

This service's ONLY effect is stamping `client_verified_at` on the matched
`Payment`/`Subscription` row. It never touches `status` — the webhook ->
outbox worker remains the sole source of truth for activation. Exists
purely so `GET /checkout/session/{id}` can report a genuine `VERIFYING`
state instead of the frontend polling blind between "widget closed" and
"webhook processed".
"""

import hashlib
import hmac
import uuid

from app.core.config import Settings
from app.repositories.payment_repository import PaymentRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.checkout import CheckoutVerifyRequest
from app.services.exceptions import PaymentNotFound, SubscriptionNotFound
from sendlo_shared.exceptions import ForbiddenException
from sendlo_shared.utils import utcnow


class InvalidCheckoutSignature(ForbiddenException):
    def __init__(self, message: str = "Invalid checkout signature", **kwargs) -> None:
        super().__init__(message, **kwargs)


def _sign(message: str, *, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


class CheckoutVerifyService:
    def __init__(
        self,
        *,
        settings: Settings,
        payment_repo: PaymentRepository,
        subscription_repo: SubscriptionRepository,
    ) -> None:
        self._settings = settings
        self._payments = payment_repo
        self._subscriptions = subscription_repo

    async def verify(self, *, user_id: uuid.UUID, request: CheckoutVerifyRequest) -> None:
        if request.razorpay_order_id is not None:
            await self._verify_order(user_id=user_id, request=request)
        else:
            await self._verify_subscription(user_id=user_id, request=request)

    async def _verify_order(self, *, user_id: uuid.UUID, request: CheckoutVerifyRequest) -> None:
        message = f"{request.razorpay_order_id}|{request.razorpay_payment_id}"
        expected = _sign(message, secret=self._settings.razorpay_key_secret)
        if not hmac.compare_digest(expected, request.razorpay_signature):
            raise InvalidCheckoutSignature()

        payment = await self._payments.get_by_provider_order_id(request.razorpay_order_id)
        if payment is None or payment.user_id != user_id:
            raise PaymentNotFound()
        if payment.client_verified_at is None:
            payment.client_verified_at = utcnow()
            await self._payments.save(payment)

    async def _verify_subscription(self, *, user_id: uuid.UUID, request: CheckoutVerifyRequest) -> None:
        message = f"{request.razorpay_payment_id}|{request.razorpay_subscription_id}"
        expected = _sign(message, secret=self._settings.razorpay_key_secret)
        if not hmac.compare_digest(expected, request.razorpay_signature):
            raise InvalidCheckoutSignature()

        subscription = await self._subscriptions.get_by_provider_subscription_id(request.razorpay_subscription_id)
        if subscription is None or subscription.user_id != user_id:
            raise SubscriptionNotFound()
        if subscription.client_verified_at is None:
            subscription.client_verified_at = utcnow()
            await self._subscriptions.save(subscription)
