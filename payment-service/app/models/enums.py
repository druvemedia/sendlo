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


class RenewalMode(StrEnum):
    """How a recurring-priced (`MONTHLY`/`YEARLY`) plan's subscription is
    kept alive. `AUTO` is a real Razorpay Subscription (auto-debit,
    `provider_subscription_id` populated). `MANUAL` has no Razorpay
    Subscription object at all (`provider_subscription_id` stays NULL
    forever) — the creator pays via a one-time order and renews by paying
    again before `current_period_end`/`grace_until` passes. Chosen at
    checkout time, independent of the plan's own `billing_interval` (which
    only describes the entitlement period length).
    """

    AUTO = "AUTO"
    MANUAL = "MANUAL"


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


class FeatureType(StrEnum):
    """Display/input-rendering hint for the Admin Panel — storage and merge
    mechanics on `Plan.features`/`*_override` are identical regardless of
    type (always a JSONB leaf, deep-merged); this only tells the admin UI
    which control to render for a given feature key."""

    BOOLEAN = "BOOLEAN"
    NUMERIC = "NUMERIC"
    CONFIG = "CONFIG"


class FeatureStatus(StrEnum):
    """`DEPRECATED` rejects the key on *new* writes (plan/override create or
    update) but is still tolerated on read — an existing plan referencing a
    deprecated key keeps resolving exactly as before. There is no `DELETE`
    for a feature (see `Feature` model docstring); deprecation is the safe
    substitute."""

    ACTIVE = "ACTIVE"
    DEPRECATED = "DEPRECATED"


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
