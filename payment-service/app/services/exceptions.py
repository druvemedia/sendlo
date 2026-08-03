"""payment-service-specific exceptions. Subclass `sendlo_shared.exceptions`
so they get the standard response envelope for free when raised from an API
route — exact convention already used by automation-service's
`app/services/exceptions.py`.
"""

from sendlo_shared.exceptions import ConflictException, ForbiddenException, NotFoundException


class PlanNotFound(NotFoundException):
    def __init__(self, message: str = "Plan not found", **kwargs) -> None:
        super().__init__(message, **kwargs)


class SubscriptionNotFound(NotFoundException):
    def __init__(self, message: str = "Subscription not found", **kwargs) -> None:
        super().__init__(message, **kwargs)


class PaymentNotFound(NotFoundException):
    def __init__(self, message: str = "Payment not found", **kwargs) -> None:
        super().__init__(message, **kwargs)


class InvoiceNotFound(NotFoundException):
    def __init__(self, message: str = "Invoice not found", **kwargs) -> None:
        super().__init__(message, **kwargs)


class SubscriptionAlreadyExists(ConflictException):
    """Raised when a user tries to start a second subscription while one
    non-terminal subscription already exists (see plan deviation #4)."""

    def __init__(self, message: str = "You already have an active subscription", **kwargs) -> None:
        super().__init__(message, **kwargs)


class SubscriptionAlreadyTerminal(ConflictException):
    """Raised by cancel/resume once a subscription has already reached
    CANCELLED/EXPIRED — genuinely too late, a new subscription is needed."""

    def __init__(self, message: str = "This subscription has already ended", **kwargs) -> None:
        super().__init__(message, **kwargs)


class CheckoutInProgress(ConflictException):
    """Raised when a duplicate checkout request arrives while the first is
    still being created (short-TTL Redis lock, not yet a cached response)."""

    def __init__(self, message: str = "Checkout already in progress", **kwargs) -> None:
        super().__init__(message, **kwargs)


class InvalidWebhookSignature(ForbiddenException):
    def __init__(self, message: str = "Invalid webhook signature", **kwargs) -> None:
        super().__init__(message, **kwargs)


class ManualRenewalNotApplicable(ConflictException):
    """Raised by `POST /subscription/manual-renew` when the caller's current
    subscription isn't `renewal_mode=MANUAL` — an AUTO subscription renews
    itself via Razorpay, there's nothing to manually pay here."""

    def __init__(self, message: str = "This subscription does not use manual renewal", **kwargs) -> None:
        super().__init__(message, **kwargs)


class PaymentNotRetryable(ConflictException):
    """Raised by `POST /payments/{id}/retry` when the payment isn't `FAILED`,
    or is linked to a subscription that's no longer the caller's current
    one (already superseded, cancelled, or expired)."""

    def __init__(self, message: str = "This payment cannot be retried", **kwargs) -> None:
        super().__init__(message, **kwargs)


class PlanChangeNotAllowed(ConflictException):
    """Raised by `POST /subscription/change-plan` for: the same plan
    requested again, a `ONE_TIME` plan on either side (no period to change
    between), or `effective=immediate` requested for a downgrade (never
    supported — see the plan's Phase 5)."""

    def __init__(self, message: str = "This plan change is not allowed", **kwargs) -> None:
        super().__init__(message, **kwargs)


class RenewalModeNotAllowed(ConflictException):
    """Raised by `POST /checkout/order` when the requested `renewal_mode`
    isn't permitted for the target plan (`Plan.allow_auto_subscription`/
    `allow_manual_payment` — Payment Service 2.0.1)."""

    def __init__(self, message: str = "This renewal mode is not available for this plan", **kwargs) -> None:
        super().__init__(message, **kwargs)
