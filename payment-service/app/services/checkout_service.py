"""Checkout: the entry point for both one-time payments and new
subscriptions. Amount/currency always come from the referenced `plans` row
— `CheckoutRequest` carries no amount field at all (see plan deviation #5).

Idempotency is two-layered in Redis:
  1. A short-TTL lock (`checkout:lock:{user_id}:{key}`) blocks a genuinely
     concurrent duplicate request while the Razorpay call is still in
     flight (`CheckoutInProgress`, 409).
  2. A longer-TTL cached **response** (`checkout:response:{user_id}:{key}`)
     makes a retried identical request (e.g. a flaky-network resubmit)
     return the exact same order/subscription artifacts instead of
     creating a second charge — this is what makes a duplicate checkout a
     safe no-op rather than an error.
"""

import uuid

from app.core.config import Settings
from app.models.enums import BillingInterval
from app.models.payment import Payment
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.schemas.checkout import CheckoutResponse
from app.schemas.plan import PlanResponse
from app.services.exceptions import CheckoutInProgress, PlanNotFound
from app.services.subscription_service import SubscriptionService
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.redis import RedisClient


class CheckoutService:
    def __init__(
        self,
        *,
        settings: Settings,
        plan_repo: PlanRepository,
        payment_repo: PaymentRepository,
        subscription_service: SubscriptionService,
        razorpay: RazorpayProvider,
        redis_client: RedisClient,
    ) -> None:
        self._settings = settings
        self._plans = plan_repo
        self._payments = payment_repo
        self._subscriptions = subscription_service
        self._razorpay = razorpay
        self._redis = redis_client

    async def create_checkout(
        self, *, user_id: uuid.UUID, plan_id: uuid.UUID, idempotency_key: str
    ) -> CheckoutResponse:
        response_cache_key = f"checkout:response:{user_id}:{idempotency_key}"
        cached = await self._redis.get_json(response_cache_key)
        if cached is not None:
            return CheckoutResponse.model_validate(cached)

        lock_key = f"checkout:lock:{user_id}:{idempotency_key}"
        acquired = await self._redis.acquire_idempotency_lock(
            lock_key, ttl_seconds=self._settings.checkout_lock_ttl_seconds
        )
        if not acquired:
            raise CheckoutInProgress()

        try:
            plan = await self._plans.get_by_id(plan_id)
            if plan is None or not plan.active:
                raise PlanNotFound()

            if plan.billing_interval == BillingInterval.ONE_TIME:
                response = await self._checkout_one_time(user_id=user_id, plan=plan)
            else:
                response = await self._checkout_subscription(user_id=user_id, plan=plan)

            await self._redis.set_json(
                response_cache_key,
                response.model_dump(mode="json"),
                ttl_seconds=self._settings.checkout_idempotency_ttl_seconds,
            )
            return response
        finally:
            await self._redis.release_idempotency_lock(lock_key)

    async def _checkout_one_time(self, *, user_id: uuid.UUID, plan) -> CheckoutResponse:
        # Razorpay caps `receipt` at 40 characters — a full UUID user_id
        # plus a random suffix would overflow that, so only a fragment of
        # each is used. Uniqueness (not full traceability) is the point;
        # the real cross-reference back to `user_id` is the `payments` row
        # itself via `provider_order_id`.
        receipt = f"co-{user_id.hex[:8]}-{uuid.uuid4().hex[:16]}"
        order = await self._razorpay.create_order(amount=plan.amount, currency=plan.currency, receipt=receipt)

        payment = Payment(
            user_id=user_id,
            plan_id=plan.id,
            provider_order_id=order["id"],
            amount=plan.amount,
            currency=plan.currency,
        )
        await self._payments.create(payment)

        return CheckoutResponse(
            checkout_type="order",
            razorpay_key_id=self._settings.razorpay_key_id,
            plan=PlanResponse.model_validate(plan),
            order_id=order["id"],
            amount=plan.amount,
            currency=plan.currency,
        )

    async def _checkout_subscription(self, *, user_id: uuid.UUID, plan) -> CheckoutResponse:
        subscription = await self._subscriptions.create_subscription(user_id=user_id, plan=plan)

        return CheckoutResponse(
            checkout_type="subscription",
            razorpay_key_id=self._settings.razorpay_key_id,
            plan=PlanResponse.model_validate(plan),
            subscription_id=subscription.id,
            provider_subscription_id=subscription.provider_subscription_id,
            short_url=subscription.short_url,
            status=subscription.status.value,
        )
