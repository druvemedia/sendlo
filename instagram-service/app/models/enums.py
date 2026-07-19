"""Domain enums specific to instagram-service. Kept local (not in shared-lib)
because they're business concepts owned by this service, not cross-cutting
infrastructure.
"""

from enum import StrEnum


class AccountType(StrEnum):
    """Mirrors the `account_type` values Meta's Graph API returns for an IG account."""

    BUSINESS = "BUSINESS"
    MEDIA_CREATOR = "MEDIA_CREATOR"
    PERSONAL = "PERSONAL"


class DeliveryStatus(StrEnum):
    """Mirrors `webhook.events.processing_status` on purpose — same outbox-style
    shape (PENDING -> terminal state, with attempt/backoff bookkeeping on the
    row rather than a separate RETRYING state) proven out in Milestone 5/6.
    """

    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
