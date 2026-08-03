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
from app.models.enums import BillingInterval, PaymentStatus, RenewalMode
from app.models.payment import Payment
from app.models.plan import Plan
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.schemas.checkout import CheckoutResponse
from app.schemas.payment import PaymentRetryResponse
from app.schemas.plan import PlanResponse
from app.schemas.subscription import PlanChangeResponse, SubscriptionResponse
from app.services.exceptions import (
    CheckoutInProgress,
    ManualRenewalNotApplicable,
    PaymentNotFound,
    PaymentNotRetryable,
    PlanChangeNotAllowed,
    PlanNotFound,
    RenewalModeNotAllowed,
)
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
        audit_log_repo: AuditLogRepository,
    ) -> None:
        self._settings = settings
        self._plans = plan_repo
        self._payments = payment_repo
        self._subscriptions = subscription_service
        self._razorpay = razorpay
        self._redis = redis_client
        self._audit = audit_log_repo

    async def create_checkout(
        self,
        *,
        user_id: uuid.UUID,
        plan_id: uuid.UUID,
        idempotency_key: str,
        renewal_mode: RenewalMode = RenewalMode.AUTO,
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
                # renewal_mode has no meaning for a plan with no period —
                # always the plain order path, regardless of what was asked.
                response = await self._checkout_one_time(user_id=user_id, plan=plan)
            elif renewal_mode == RenewalMode.MANUAL:
                if not plan.allow_manual_payment:
                    raise RenewalModeNotAllowed()
                response = await self._checkout_manual(user_id=user_id, plan=plan)
            else:
                if not plan.allow_auto_subscription:
                    raise RenewalModeNotAllowed()
                response = await self._checkout_subscription(user_id=user_id, plan=plan)

            await self._redis.set_json(
                response_cache_key,
                response.model_dump(mode="json"),
                ttl_seconds=self._settings.checkout_idempotency_ttl_seconds,
            )
            return response
        finally:
            await self._redis.release_idempotency_lock(lock_key)

    async def _create_order_response(
        self,
        *,
        user_id: uuid.UUID,
        plan: Plan,
        receipt_prefix: str,
        subscription_id: uuid.UUID | None = None,
        subscription_status: str | None = None,
        retry_of_payment_id: uuid.UUID | None = None,
    ) -> CheckoutResponse:
        """The shared core of every Razorpay Order creation path
        (`_checkout_one_time`, `_checkout_manual`, `create_manual_renewal`,
        `create_retry_order`) — a real Checkout.js `order_id` widget, a
        `Payment` row, and an audit trail entry. `subscription_id` links it
        to an existing `Subscription` (MANUAL first-purchase/renewal/retry);
        `None` for a pure one-time purchase.

        Razorpay caps `receipt` at 40 characters — a full UUID user_id plus
        a random suffix would overflow that, so only a fragment of each is
        used. Uniqueness (not full traceability) is the point; the real
        cross-reference back to `user_id` is the `payments` row itself.
        """
        receipt = f"{receipt_prefix}-{user_id.hex[:8]}-{uuid.uuid4().hex[:16]}"
        order = await self._razorpay.create_order(amount=plan.amount, currency=plan.currency, receipt=receipt)

        payment = Payment(
            user_id=user_id,
            plan_id=plan.id,
            subscription_id=subscription_id,
            provider_order_id=order["id"],
            amount=plan.amount,
            currency=plan.currency,
        )
        await self._payments.create(payment)

        audit_payload = {"provider_order_id": order["id"], "amount": plan.amount}
        if subscription_id is not None:
            audit_payload["subscription_id"] = str(subscription_id)
        if retry_of_payment_id is not None:
            audit_payload["retry_of_payment_id"] = str(retry_of_payment_id)
        await self._audit.record(
            entity_type="payment", entity_id=payment.id, action="payment.order_created", payload=audit_payload
        )

        return CheckoutResponse(
            checkout_type="order",
            razorpay_key_id=self._settings.razorpay_key_id,
            plan=PlanResponse.model_validate(plan),
            order_id=order["id"],
            payment_id=payment.id,
            subscription_id=subscription_id,
            amount=plan.amount,
            currency=plan.currency,
            status=subscription_status,
        )

    async def _checkout_one_time(self, *, user_id: uuid.UUID, plan: Plan) -> CheckoutResponse:
        return await self._create_order_response(user_id=user_id, plan=plan, receipt_prefix="co")

    async def _checkout_subscription(self, *, user_id: uuid.UUID, plan: Plan) -> CheckoutResponse:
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

    async def _checkout_manual(self, *, user_id: uuid.UUID, plan: Plan) -> CheckoutResponse:
        """MANUAL renewal_mode on a MONTHLY/YEARLY plan: same Razorpay
        Order flow as `_checkout_one_time` (a real Checkout.js `order_id`
        widget, no hosted redirect involved) — the only difference is a
        `Subscription` row exists alongside the `Payment`, so the entitlement
        this grants has a period and can later be renewed instead of being a
        true one-off purchase.
        """
        subscription = await self._subscriptions.create_manual_subscription(user_id=user_id, plan=plan)
        response = await self._create_order_response(
            user_id=user_id, plan=plan, receipt_prefix="co",
            subscription_id=subscription.id, subscription_status=subscription.status.value,
        )
        # Also on the subscription's own trail — "why did my plan expire" /
        # "did my renewal go through" debugging reads one entity's history,
        # not two; a subscription-side entry makes this checkout visible
        # from that side too, distinct from the "subscription.created" row
        # already written by `create_manual_subscription` a moment earlier.
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.manual_order_created",
            payload={"payment_id": str(response.payment_id), "provider_order_id": response.order_id},
        )
        return response

    async def create_manual_renewal(self, *, user_id: uuid.UUID) -> CheckoutResponse:
        """`POST /subscription/manual-renew`'s underlying action — a fresh
        Razorpay Order for the caller's *existing* MANUAL subscription
        (never a new checkout row; see the plan's Phase 2 for why "renew
        before it expires via a second checkout" isn't reachable and this
        has to operate on the existing subscription instead). Activation of
        the resulting payment (extending `current_period_end`) happens the
        same way the first payment does — `payment_outbox_worker` ->
        `SubscriptionService.handle_manual_payment_captured`.
        """
        subscription = await self._subscriptions.get_current_subscription(user_id=user_id)
        if subscription.renewal_mode != RenewalMode.MANUAL:
            raise ManualRenewalNotApplicable()

        # A scheduled next-cycle plan change (Phase 5) is applied to the
        # very next renewal order's amount, not a separate action — the
        # capture handler (`handle_manual_payment_captured`) recognizes the
        # resulting payment's plan_id against `pending_plan_id` and applies
        # it. subscriptions.plan_id/pending_plan_id are FK-enforced — either
        # always resolves.
        plan_id = subscription.pending_plan_id or subscription.plan_id
        plan = await self._plans.get_by_id(plan_id)
        response = await self._create_order_response(
            user_id=user_id, plan=plan, receipt_prefix="mr",
            subscription_id=subscription.id, subscription_status=subscription.status.value,
        )
        await self._audit.record(
            entity_type="subscription",
            entity_id=subscription.id,
            action="subscription.manual_renewal_order_created",
            payload={"payment_id": str(response.payment_id), "provider_order_id": response.order_id},
        )
        return response

    async def create_retry_order(self, *, user_id: uuid.UUID, payment_id: uuid.UUID) -> PaymentRetryResponse:
        """`POST /payments/{payment_id}/retry`'s underlying action — scoped
        to one-time and MANUAL-renewal payments only (payment-service fully
        controls the order in both cases). An AUTO subscription's failed
        renewal charge has no self-service retry here — that's Razorpay's
        own dunning schedule (see `subscription_worker`'s reconciliation
        sweep and the plan's open question on whether Razorpay even exposes
        a "retry this charge now" capability).
        """
        payment = await self._payments.get_by_id(payment_id)
        if payment is None or payment.user_id != user_id:
            raise PaymentNotFound()
        if payment.status != PaymentStatus.FAILED:
            raise PaymentNotRetryable("Only a failed payment can be retried")

        # payments.plan_id is NOT NULL and FK-enforced — always resolves.
        plan = await self._plans.get_by_id(payment.plan_id)

        subscription_id = None
        subscription_status = None
        if payment.subscription_id is not None:
            # A FAILED Payment with subscription_id set is always a MANUAL
            # order today (AUTO's own charges arrive via `subscription.charged`
            # -> `record_subscription_charge`, which never sets status=FAILED —
            # see payment_outbox_worker) — no renewal_mode branch needed here.
            # `get_current_subscription` only ever returns a non-terminal row
            # (or raises SubscriptionNotFound if none exists, e.g. the
            # subscription this payment belonged to has since been abandoned/
            # cancelled) — a real distinct check is whether it's still the
            # SAME subscription this failed payment was for, since the user
            # may have since started an entirely different one.
            subscription = await self._subscriptions.get_current_subscription(user_id=user_id)
            if subscription.id != payment.subscription_id:
                raise PaymentNotRetryable("This subscription has changed since this payment — start a new checkout instead")
            subscription_id = subscription.id
            subscription_status = subscription.status.value

        checkout = await self._create_order_response(
            user_id=user_id, plan=plan, receipt_prefix="rt",
            subscription_id=subscription_id, subscription_status=subscription_status,
            retry_of_payment_id=payment.id,
        )
        return PaymentRetryResponse(payment_id=payment.id, checkout=checkout)

    async def create_plan_change(
        self, *, user_id: uuid.UUID, new_plan_id: uuid.UUID, effective: str = "next_cycle"
    ) -> PlanChangeResponse:
        """`POST /subscription/change-plan`'s underlying action — upgrade
        or downgrade, either deferred to the next billing cycle (both
        directions, both renewal modes) or immediate (upgrade only,
        confirmed decision: full new-plan price now, no proration).
        """
        subscription = await self._subscriptions.get_current_subscription(user_id=user_id)
        new_plan = await self._plans.get_by_id(new_plan_id)
        if new_plan is None or not new_plan.active:
            raise PlanNotFound()
        if new_plan.billing_interval == BillingInterval.ONE_TIME:
            raise PlanChangeNotAllowed("Cannot change to a one-time plan")
        if new_plan.id == subscription.plan_id:
            raise PlanChangeNotAllowed("Already on this plan")

        # subscriptions.plan_id is FK-enforced — always resolves.
        current_plan = await self._plans.get_by_id(subscription.plan_id)
        is_upgrade = new_plan.amount > current_plan.amount

        if effective == "immediate":
            if not is_upgrade:
                raise PlanChangeNotAllowed("Only an upgrade can take effect immediately — a downgrade always applies at the next billing cycle")
            checkout = await self._create_immediate_upgrade(user_id=user_id, subscription=subscription, new_plan=new_plan)
            return PlanChangeResponse(effective="immediate", subscription=None, checkout=checkout)

        updated = await self._subscriptions.request_plan_change(user_id=user_id, new_plan=new_plan)
        return PlanChangeResponse(
            effective="next_cycle", subscription=SubscriptionResponse.model_validate(updated), checkout=None
        )

    async def _create_immediate_upgrade(self, *, user_id: uuid.UUID, subscription, new_plan: Plan) -> CheckoutResponse:
        if subscription.renewal_mode == RenewalMode.MANUAL:
            # Same order-creation core as any other MANUAL payment — the new
            # plan's full amount, right now, linked to the same subscription
            # row. `handle_manual_payment_captured` recognizes the plan_id
            # mismatch and resets the period fresh from now on capture.
            return await self._create_order_response(
                user_id=user_id, plan=new_plan, receipt_prefix="up",
                subscription_id=subscription.id, subscription_status=subscription.status.value,
            )

        # AUTO: cancel the old Razorpay subscription now, create a new one
        # for the new plan now — two already-tested primitives, no new
        # Razorpay API surface (see the plan's Phase 5 for why this was
        # chosen over an unverified proration/plan-update endpoint). The
        # new subscription starts PENDING exactly like any brand-new one —
        # the creator completes a fresh mandate via the same Checkout.js
        # widget, no special-casing needed on the frontend.
        await self._subscriptions.cancel_subscription(user_id=user_id, cancel_at_period_end=False)
        new_subscription = await self._subscriptions.create_subscription(user_id=user_id, plan=new_plan)
        return CheckoutResponse(
            checkout_type="subscription",
            razorpay_key_id=self._settings.razorpay_key_id,
            plan=PlanResponse.model_validate(new_plan),
            subscription_id=new_subscription.id,
            provider_subscription_id=new_subscription.provider_subscription_id,
            short_url=new_subscription.short_url,
            status=new_subscription.status.value,
        )
