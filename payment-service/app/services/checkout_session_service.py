"""`GET /checkout/session/{id}` — the read composition the post-checkout
success/failure page is built directly on. Pure reads over `Payment`/
`Subscription`/`Plan` rows that already exist; writes nothing.

Speaks product language, not raw DB status codes: one `state` enum instead
of booleans, nested summaries instead of a flat field bag. See the plan's
Phase 1 (M1.3) for the full CheckoutSessionState -> underlying-status mapping
this implements.
"""

import uuid

from app.models.enums import PaymentStatus, SubscriptionStatus
from app.models.payment import Payment
from app.models.subscription import Subscription
from app.repositories.payment_repository import PaymentRepository
from app.repositories.plan_repository import PlanRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.checkout import (
    CheckoutSessionResponse,
    CheckoutSessionState,
    PaymentSessionSummary,
    SubscriptionSessionSummary,
)
from app.services.exceptions import PaymentNotFound

_PAYMENT_STATE: dict[PaymentStatus, CheckoutSessionState] = {
    PaymentStatus.AUTHORIZED: "VERIFYING",
    PaymentStatus.CAPTURED: "PAID",
    PaymentStatus.FAILED: "FAILED",
    # REFUNDED isn't reachable yet (Phase 4 wires refund handling) — closest
    # honest mapping once it is, not treated specially here.
    PaymentStatus.REFUNDED: "CANCELLED",
}

_SUBSCRIPTION_STATE: dict[SubscriptionStatus, CheckoutSessionState] = {
    SubscriptionStatus.TRIAL: "PAID",
    SubscriptionStatus.ACTIVE: "PAID",
    # Still entitled during grace (matches Phase 4's grace semantics once it
    # ships) — a subscription reaching PAST_DUE moments after checkout is a
    # rare edge case, not the common path this maps for.
    SubscriptionStatus.PAST_DUE: "PAID",
    SubscriptionStatus.CANCELLED: "CANCELLED",
    SubscriptionStatus.EXPIRED: "EXPIRED",
}


class CheckoutSessionService:
    def __init__(
        self,
        *,
        payment_repo: PaymentRepository,
        subscription_repo: SubscriptionRepository,
        plan_repo: PlanRepository,
    ) -> None:
        self._payments = payment_repo
        self._subscriptions = subscription_repo
        self._plans = plan_repo

    async def get_session(self, *, user_id: uuid.UUID, session_id: uuid.UUID) -> CheckoutSessionResponse:
        payment = await self._payments.get_by_id(session_id)
        if payment is not None and payment.user_id == user_id:
            return await self._from_payment(payment)

        subscription = await self._subscriptions.get_by_id(session_id)
        if subscription is not None and subscription.user_id == user_id:
            return await self._from_subscription(subscription)

        raise PaymentNotFound("Checkout session not found")

    async def _from_payment(self, payment: Payment) -> CheckoutSessionResponse:
        if payment.status == PaymentStatus.CREATED:
            state: CheckoutSessionState = "VERIFYING" if payment.client_verified_at else "CREATED"
        else:
            state = _PAYMENT_STATE[payment.status]

        return CheckoutSessionResponse(
            state=state,
            payment=PaymentSessionSummary(id=payment.id, amount=payment.amount, currency=payment.currency),
            failure_reason=payment.error_description if payment.status == PaymentStatus.FAILED else None,
            # One-time/manual-renewal orders are exactly what Phase 4's
            # POST /payments/{id}/retry is scoped to — any FAILED payment on
            # this path is eligible today (no fraud-block/duplicate-charge
            # flag exists yet to further narrow this).
            retry_allowed=payment.status == PaymentStatus.FAILED,
        )

    async def _from_subscription(self, subscription: Subscription) -> CheckoutSessionResponse:
        if subscription.status == SubscriptionStatus.PENDING:
            state: CheckoutSessionState = "VERIFYING" if subscription.client_verified_at else "PENDING"
        else:
            state = _SUBSCRIPTION_STATE[subscription.status]

        plan = await self._plans.get_by_id(subscription.plan_id)
        plan_name = plan.name if plan is not None else "Unknown"

        return CheckoutSessionResponse(
            state=state,
            subscription=SubscriptionSessionSummary(
                id=subscription.id,
                plan=plan_name,
                renewal_mode=subscription.renewal_mode.value,
                next_billing=subscription.current_period_end.isoformat()
                if subscription.current_period_end
                else None,
            ),
            # Deliberately always False here, not an oversight: no retry
            # mechanism exists for a subscription-backed session yet — an
            # AUTO subscription's failed renewal charge is Razorpay's own
            # dunning schedule (see Phase 4), and a MANUAL subscription is
            # renewed via POST /subscription/manual-renew (Phase 2), not
            # this endpoint's retry flag.
            retry_allowed=False,
        )
