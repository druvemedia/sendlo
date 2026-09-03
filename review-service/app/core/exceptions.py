"""review-service-local exceptions.

Only for cases the shared `sendlo_shared.exceptions` hierarchy doesn't
already cover. Both subclass `AppException`, so the shared
`register_exception_handlers` renders them in the standard envelope with
their declared status code — no handler wiring needed here.
"""

from sendlo_shared.exceptions import AppException


class CampaignInactiveError(AppException):
    """A campaign (or its location/business) exists but is deactivated. A
    customer who scanned a since-retired QR should get a clear "this page is
    no longer active" (410 Gone), distinct from a genuinely unknown token
    (404)."""

    status_code = 410
    error_code = "CAMPAIGN_INACTIVE"

    def __init__(self, message: str = "This review page is no longer active", **kwargs) -> None:
        super().__init__(message, **kwargs)


class SessionExpiredError(AppException):
    """The review session exists but is past its `expires_at`. The customer
    should start a fresh session rather than resume a stale one."""

    status_code = 410
    error_code = "SESSION_EXPIRED"

    def __init__(self, message: str = "This review session has expired", **kwargs) -> None:
        super().__init__(message, **kwargs)
