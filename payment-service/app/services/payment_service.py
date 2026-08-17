"""Payment records. `record_captured`/`record_failed` handle the one-time
(`ONE_TIME` plan) checkout path — matched by `provider_order_id` against
the `CREATED` row `CheckoutService` inserted. `record_subscription_charge`
handles subscription billing-cycle charges instead, which never went
through `CheckoutService` (Razorpay's `subscription.charged` webhook is the
first sighting) — see `payment_outbox_worker` for how the two paths are
told apart.

All three are called only by `payment_outbox_worker`'s webhook-type
dispatch and return the domain event(s) to publish, never publishing
themselves — same pattern as `SubscriptionService`'s `mark_*` methods.
"""

import uuid
from datetime import datetime, timezone

from app.models.enums import PaymentStatus
from app.models.payment import Payment
from app.models.subscription import Subscription
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.payment_repository import PaymentRepository
from app.services.exceptions import PaymentNotFound
from sendlo_shared.event_bus import (
    PaymentDisputeCreatedEvent,
    PaymentFailedEvent,
    PaymentRefundedEvent,
    PaymentSucceededEvent,
)
from sendlo_shared.logging import get_logger

logger = get_logger("payment-service.payment_service")


def _extract_entity(payload: dict, name: str) -> dict:
    return payload.get("payload", {}).get(name, {}).get("entity", {})


def _extract_payment_entity(payload: dict) -> dict:
    return _extract_entity(payload, "payment")


class PaymentService:
    def __init__(self, *, payment_repo: PaymentRepository, audit_log_repo: AuditLogRepository) -> None:
        self._payments = payment_repo
        self._audit = audit_log_repo

    async def get_payment(self, *, user_id: uuid.UUID, payment_id: uuid.UUID) -> Payment:
        payment = await self._payments.get_by_id(payment_id)
        if payment is None or payment.user_id != user_id:
            raise PaymentNotFound()
        return payment

    async def list_payments(self, *, user_id: uuid.UUID) -> list[Payment]:
        return await self._payments.list_for_user(user_id)

    async def record_captured(self, *, payload: dict) -> PaymentSucceededEvent | None:
        """Razorpay's `payment.captured` webhook — the one-time checkout
        path only. Returns `None` (a safe no-op) if no matching
        `provider_order_id` row exists, since that means this capture
        belongs to a subscription charge instead (handled by
        `record_subscription_charge`), not a genuine processing failure.
        """
        entity = _extract_payment_entity(payload)
        order_id = entity.get("order_id")
        payment = await self._payments.get_by_provider_order_id(order_id) if order_id else None
        if payment is None:
            logger.info("payment.captured_no_matching_order", extra={"order_id": order_id})
            return None

        payment.provider_payment_id = entity.get("id")
        payment.method = entity.get("method")
        payment.status = PaymentStatus.CAPTURED
        payment.captured_at = datetime.now(timezone.utc)
        await self._audit.record(
            entity_type="payment", entity_id=payment.id, action="payment.captured", payload={"amount": payment.amount}
        )
        await self._payments.save(payment)

        return PaymentSucceededEvent(
            user_id=str(payment.user_id),
            payment_id=str(payment.id),
            provider_payment_id=payment.provider_payment_id,
            provider_order_id=payment.provider_order_id,
            subscription_id=str(payment.subscription_id) if payment.subscription_id else None,
            plan_id=str(payment.plan_id),
            amount=payment.amount,
            currency=payment.currency,
        )

    async def record_failed(self, *, payload: dict) -> PaymentFailedEvent | None:
        """Razorpay's `payment.failed` webhook — one-time checkout path
        only, same matching rule as `record_captured`."""
        entity = _extract_payment_entity(payload)
        order_id = entity.get("order_id")
        payment = await self._payments.get_by_provider_order_id(order_id) if order_id else None
        if payment is None:
            logger.info("payment.failed_no_matching_order", extra={"order_id": order_id})
            return None

        payment.provider_payment_id = entity.get("id")
        payment.status = PaymentStatus.FAILED
        payment.error_code = entity.get("error_code")
        payment.error_description = entity.get("error_description")
        await self._audit.record(
            entity_type="payment",
            entity_id=payment.id,
            action="payment.failed",
            payload={"error_code": payment.error_code},
        )
        await self._payments.save(payment)

        return PaymentFailedEvent(
            user_id=str(payment.user_id),
            payment_id=str(payment.id),
            provider_payment_id=payment.provider_payment_id,
            provider_order_id=payment.provider_order_id,
            subscription_id=str(payment.subscription_id) if payment.subscription_id else None,
            plan_id=str(payment.plan_id),
            amount=payment.amount,
            currency=payment.currency,
            error_code=payment.error_code,
            error_description=payment.error_description,
        )

    async def record_subscription_charge(self, *, subscription: Subscription, payload: dict) -> PaymentSucceededEvent:
        """Razorpay's `subscription.charged` webhook: creates a brand-new
        `Payment` row (never went through `CheckoutService`) for one
        billing-cycle charge."""
        entity = _extract_payment_entity(payload)
        payment = Payment(
            user_id=subscription.user_id,
            plan_id=subscription.plan_id,
            subscription_id=subscription.id,
            provider_payment_id=entity.get("id"),
            amount=entity.get("amount", 0),
            currency=entity.get("currency", "INR"),
            method=entity.get("method"),
            status=PaymentStatus.CAPTURED,
            captured_at=datetime.now(timezone.utc),
        )
        await self._payments.create(payment)
        await self._audit.record(
            entity_type="payment",
            entity_id=payment.id,
            action="payment.captured",
            payload={"amount": payment.amount, "subscription_id": str(subscription.id)},
        )

        return PaymentSucceededEvent(
            user_id=str(payment.user_id),
            payment_id=str(payment.id),
            provider_payment_id=payment.provider_payment_id,
            provider_order_id=None,
            subscription_id=str(subscription.id),
            plan_id=str(subscription.plan_id),
            amount=payment.amount,
            currency=payment.currency,
        )

    async def record_refunded(self, *, payload: dict) -> PaymentRefundedEvent | None:
        """Razorpay's refund webhook (Payment Service 2.0, Phase 4) —
        **recording only**: flips `Payment.status` to `REFUNDED` and
        publishes an event; does NOT touch any associated `Subscription`.
        Whether a refund should also revoke entitlement (e.g. cancel a
        MANUAL subscription bought via this payment) is a deliberate
        follow-up product decision, not made here — auto-revoking on every
        refund, including partial/goodwill ones, could be an unwelcome
        surprise if decided implicitly.

        Matched by `provider_payment_id` (a refund always references an
        already-captured payment, never an order) — `None` if no matching
        payment exists, a safe no-op rather than a processing failure.
        """
        refund_entity = _extract_entity(payload, "refund")
        provider_payment_id = refund_entity.get("payment_id")
        payment = await self._payments.get_by_provider_payment_id(provider_payment_id) if provider_payment_id else None
        if payment is None:
            logger.info("payment.refund_no_matching_payment", extra={"provider_payment_id": provider_payment_id})
            return None

        refund_amount = refund_entity.get("amount", payment.amount)
        is_partial = refund_amount < payment.amount
        payment.status = PaymentStatus.REFUNDED
        payment.refunded_amount = refund_amount
        payment.refunded_at = datetime.now(timezone.utc)
        await self._audit.record(
            entity_type="payment",
            entity_id=payment.id,
            action="payment.refunded",
            payload={"refund_amount": refund_amount, "is_partial": is_partial},
        )
        await self._payments.save(payment)

        return PaymentRefundedEvent(
            user_id=str(payment.user_id),
            payment_id=str(payment.id),
            provider_payment_id=payment.provider_payment_id,
            subscription_id=str(payment.subscription_id) if payment.subscription_id else None,
            plan_id=str(payment.plan_id),
            amount=refund_amount,
            currency=payment.currency,
            is_partial=is_partial,
        )

    async def record_disputed(self, *, payload: dict) -> PaymentDisputeCreatedEvent | None:
        """Razorpay's dispute/chargeback webhook (Payment Service 2.0,
        Phase 4) — recording only, same reasoning as `record_refunded`. A
        dispute is a claim, not yet a completed refund — `Payment.status`
        is deliberately left unchanged here (there is no `DISPUTED` status;
        `REFUNDED` is reserved for an actual completed refund)."""
        dispute_entity = _extract_entity(payload, "dispute")
        provider_payment_id = dispute_entity.get("payment_id")
        payment = await self._payments.get_by_provider_payment_id(provider_payment_id) if provider_payment_id else None
        if payment is None:
            logger.info("payment.dispute_no_matching_payment", extra={"provider_payment_id": provider_payment_id})
            return None

        reason = dispute_entity.get("reason_code")
        await self._audit.record(
            entity_type="payment", entity_id=payment.id, action="payment.disputed", payload={"reason": reason}
        )

        return PaymentDisputeCreatedEvent(
            user_id=str(payment.user_id),
            payment_id=str(payment.id),
            provider_payment_id=payment.provider_payment_id,
            amount=dispute_entity.get("amount", payment.amount),
            currency=payment.currency,
            reason=reason,
        )


