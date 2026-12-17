"""Custom exception hierarchy shared by every service.

Route handlers and services raise these instead of raw `HTTPException` so
that error responses are consistent everywhere. Pair with
`register_exception_handlers` (re-exported below from `.handlers`) which
converts these into the standard `APIResponse` envelope.
"""

from typing import Any


class AppException(Exception):
    """Base class for all application-level exceptions.

    Attributes:
        message: Human-readable error message.
        status_code: HTTP status code to return.
        error_code: Machine-readable error code (e.g. "NOT_FOUND").
        errors: Optional list of field-level error details.
    """

    status_code: int = 500
    error_code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str = "An unexpected error occurred",
        *,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        self.message = message
        self.errors = errors or []
        super().__init__(message)


class ValidationException(AppException):
    status_code = 422
    error_code = "VALIDATION_ERROR"

    def __init__(self, message: str = "Validation failed", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class UnauthorizedException(AppException):
    status_code = 401
    error_code = "UNAUTHORIZED"

    def __init__(self, message: str = "Authentication required", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class ForbiddenException(AppException):
    status_code = 403
    error_code = "FORBIDDEN"

    def __init__(self, message: str = "You do not have access to this resource", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class NotFoundException(AppException):
    status_code = 404
    error_code = "NOT_FOUND"

    def __init__(self, message: str = "Resource not found", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class ConflictException(AppException):
    status_code = 409
    error_code = "CONFLICT"

    def __init__(self, message: str = "Resource already exists", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class GoneException(AppException):
    """An endpoint that was deliberately removed and will not come back."""

    status_code = 410
    error_code = "GONE"

    def __init__(self, message: str = "This endpoint has been removed", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class RateLimitException(AppException):
    status_code = 429
    error_code = "RATE_LIMITED"

    def __init__(self, message: str = "Too many requests", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class ExternalServiceException(AppException):
    """Raised when a downstream dependency (Meta Graph API, another microservice) fails."""

    status_code = 502
    error_code = "EXTERNAL_SERVICE_ERROR"

    def __init__(self, message: str = "An upstream service failed", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)


class UsageLimitExceededException(AppException):
    """Raised when a plan-based usage/resource limit would be exceeded
    (Usage & Limits Tracking, Phase 5+). A dedicated error code rather than
    a generic 400/409 — per the Phase 0 audit's error-contract
    recommendation, a creator-facing client needs to distinguish "your plan
    doesn't allow this" from an ordinary validation failure so it can show
    an upgrade prompt instead of a generic error message. 403, not 409:
    this isn't a conflict with existing data, it's a plan-tier permission
    boundary — same status class as `ForbiddenException`.
    """

    status_code = 403
    error_code = "USAGE_LIMIT_EXCEEDED"

    def __init__(self, message: str = "Plan limit exceeded", *, metric: str, limit: int, current: int) -> None:
        super().__init__(
            message,
            errors=[{"field": metric, "message": "limit_exceeded", "limit": limit, "current": current}],
        )
        self.metric = metric
        self.limit = limit
        self.current = current


from sendlo_shared.exceptions.handlers import register_exception_handlers  # noqa: E402

__all__ = [
    "AppException",
    "ValidationException",
    "UnauthorizedException",
    "ForbiddenException",
    "NotFoundException",
    "ConflictException",
    "GoneException",
    "RateLimitException",
    "ExternalServiceException",
    "UsageLimitExceededException",
    "register_exception_handlers",
]
