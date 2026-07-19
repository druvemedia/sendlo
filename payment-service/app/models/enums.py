"""Domain enums specific to payment-service."""

from enum import StrEnum


class SubscriptionStatus(StrEnum):
    """A subscription's lifecycle state.

    `PENDING` is created immediately after `SubscriptionService.create_subscription`
    but before any Razorpay webhook confirms the mandate — never
    optimistically `ACTIVE` (see the plan's cancel/resume and status
    sections for why). Razorpay's `subscription.authenticated` webhook
    moves `PENDING` -> `TRIAL` (if the plan has a trial) or `ACTIVE`
    (no trial).
    """

    PENDING = "PENDING"
    TRIAL = "TRIAL"
    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class PaymentStatus(StrEnum):
    CREATED = "CREATED"
    AUTHORIZED = "AUTHORIZED"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"


class InvoiceStatus(StrEnum):
    ISSUED = "ISSUED"
    PAID = "PAID"
    VOID = "VOID"


class BillingInterval(StrEnum):
    MONTHLY = "MONTHLY"
    YEARLY = "YEARLY"
    ONE_TIME = "ONE_TIME"


class ProcessingStatus(StrEnum):
    """Transactional outbox state for a received Razorpay webhook event.

    `webhook_events` doubles as the outbox table — same pattern as
    webhook-service's `events` table. Each service migrates/owns its own
    Postgres enum type independently, hence this duplication rather than a
    shared cross-service import.
    """

    PENDING = "PENDING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
