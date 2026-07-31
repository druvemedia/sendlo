"""Automation-specific exceptions. Subclass `sendlo_shared.exceptions` so
they get the standard response envelope for free when raised from an API
route, and are just as easy to catch-and-log when raised from the
comment consumer (where there's no HTTP response involved at all).
"""

from sendlo_shared.exceptions import ConflictException, NotFoundException, RateLimitException, ValidationException


class AutomationNotFound(NotFoundException):
    """Raised by the CRUD API when an automation doesn't exist or isn't owned by the caller."""

    def __init__(self, message: str = "Automation not found", **kwargs) -> None:
        super().__init__(message, **kwargs)


class WorkflowNotFound(NotFoundException):
    """Raised when an automation has no ACTIVE workflow version (either
    never published, or — unreachable in practice, since publishing always
    leaves exactly one ACTIVE row — a data inconsistency).
    """

    def __init__(self, message: str = "This automation has no published workflow", **kwargs) -> None:
        super().__init__(message, **kwargs)


class AutomationDisabled(ConflictException):
    """Defensive check in the matching flow: the matched automation was disabled
    between being selected and being executed (the repo query already filters
    on `enabled=True`, so this should be unreachable in practice).
    """

    def __init__(self, message: str = "Automation is disabled", **kwargs) -> None:
        super().__init__(message, **kwargs)


class CooldownActive(RateLimitException):
    """Raised by `CooldownManager` when the same user re-triggers an automation
    before its cooldown window has elapsed. Not an error condition end-to-end —
    the comment consumer catches this and simply skips the comment.
    """

    def __init__(self, message: str = "Automation is on cooldown for this user", **kwargs) -> None:
        super().__init__(message, **kwargs)


class TriggerLimitExceeded(RateLimitException):
    """Raised by `TriggerCounter` when a user has already hit an automation's
    `max_triggers_per_user`. Also not an end-to-end error — caught and skipped.
    """

    def __init__(self, message: str = "Automation trigger limit exceeded for this user", **kwargs) -> None:
        super().__init__(message, **kwargs)


class InvalidRegex(ValidationException):
    """Raised when creating/updating a REGEX automation with a pattern that
    doesn't compile.
    """

    def __init__(self, message: str = "Invalid regular expression", **kwargs) -> None:
        super().__init__(message, **kwargs)
