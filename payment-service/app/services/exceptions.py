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
