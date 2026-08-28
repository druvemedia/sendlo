"""Domain enums specific to whatsapp-service."""

from enum import StrEnum


class MessageDirection(StrEnum):
    """Which way a `ConversationMessage` travelled."""

    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"


class MessageStatus(StrEnum):
    """Meta's own outbound-message lifecycle (Phase 1C) — only ever set on
    `direction=OUTBOUND` rows; an inbound message has no "delivery status"
    of its own. Values match Meta's own `statuses[].status` vocabulary
    exactly, so no translation table is needed between the webhook payload
    and this column.

    Ordering matters for `ConversationMessageRepository.apply_status_update`:
    SENT < DELIVERED < READ is a strict progression (an older status must
    never overwrite a newer one, e.g. a redelivered/out-of-order "sent"
    webhook arriving after "read" was already recorded), and FAILED is
    terminal — never overwritten by, and never overwrites, anything else.
    """

    SENT = "SENT"
    DELIVERED = "DELIVERED"
    READ = "READ"
    FAILED = "FAILED"


# Strict progression rank for the non-terminal states — see
# `MessageStatus`'s own docstring. FAILED is handled as an explicit special
# case (terminal) in `apply_status_update`, not via this rank table.
MESSAGE_STATUS_RANK: dict[MessageStatus, int] = {
    MessageStatus.SENT: 1,
    MessageStatus.DELIVERED: 2,
    MessageStatus.READ: 3,
}
