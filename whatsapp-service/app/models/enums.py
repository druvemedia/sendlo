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


class AccountAuthStatus(StrEnum):
    """What Meta last said about an account's stored access token (WA-3)."""

    UNKNOWN = "UNKNOWN"  # never checked
    OK = "OK"
    INVALID_TOKEN = "INVALID_TOKEN"  # expired, revoked or malformed
    WRONG_APP = "WRONG_APP"  # issued for a Meta app other than Sendlo's
    MISSING_PERMISSION = "MISSING_PERMISSION"  # a required permission, or access to this WABA, is not granted
    WRONG_NUMBER = "WRONG_NUMBER"  # the phone number does not belong to the WABA


class SubscriptionStatus(StrEnum):
    """Whether Sendlo's Meta app is subscribed to the account's WABA. Without it Meta sends no inbound messages."""

    UNKNOWN = "UNKNOWN"  # never checked
    PENDING = "PENDING"  # not confirmed yet; retried automatically
    SUBSCRIBED = "SUBSCRIBED"  # Meta lists Sendlo's app
    FAILED = "FAILED"  # Meta refused; needs the customer


class AccountHealth(StrEnum):
    """One answer for clients, derived from the two statuses above and `connected`."""

    DISCONNECTED = "DISCONNECTED"
    ACTION_REQUIRED = "ACTION_REQUIRED"
    PENDING = "PENDING"
    HEALTHY = "HEALTHY"
    UNKNOWN = "UNKNOWN"


class OutboundSendStatus(StrEnum):
    """H3-1 — the durable state of one logical outbound-send attempt
    (`WhatsAppOutboundSend`), NOT to be confused with `MessageStatus` (Meta's
    delivery lifecycle for an already-created `ConversationMessage` row).
    This enum exists one layer earlier: it tracks whether Sendlo has even
    successfully called Meta yet, and with what outcome.

    This is schema/state foundation ONLY (H3-1) — see the H3 design doc for
    the full, approved transition rules. No code in this phase implements
    any transition between these values; that is H3-2+.

        QUEUED   — durable intent, committed, awaiting a worker
        SENDING  — atomically claimed by a worker, Meta call in flight
        SENT     — Meta returned 2xx and a wamid was actually read
        FAILED   — a confirmed, non-ambiguous outcome (Meta never received
                   the request, or explicitly rejected it) — see the design
                   doc's NOT_SENT / CONFIRMED_REJECTED taxonomy
        UNKNOWN  — an ambiguous outcome (no positive evidence either way —
                   e.g. a timeout after the request may have been
                   transmitted, a 5xx, or a worker crash with no recorded
                   outcome). Terminal. Never automatically retried, at any
                   age — see the design doc's explicit rejection of
                   "stale therefore safe to retry".
    """

    QUEUED = "QUEUED"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class SendFailureCategory(StrEnum):
    """H3-2 — the approved H3 design doc's outcome taxonomy for a
    non-ambiguous send failure, i.e. one that `WhatsAppOutboundSendRepository.
    mark_failed` (never `mark_unknown`) applies. Deliberately a *narrower*
    enum than the design doc's full four-way taxonomy
    (NOT_SENT / CONFIRMED_REJECTED / CONFIRMED_ACCEPTED / AMBIGUOUS):
    `CONFIRMED_ACCEPTED` has its own dedicated method (`mark_sent`, no
    category needed) and `AMBIGUOUS` has its own dedicated method
    (`mark_unknown`) — see the design doc's explicit requirement that an
    ambiguous outcome must never be recorded as a retryable (or any) FAILED
    row. This enum only distinguishes the two flavors of CONFIRMED_REJECTED
    (the 429 case is retryable per rate-limit policy, an ordinary 4xx is
    not) alongside NOT_SENT.

    Not persisted as its own database column (see H3-1's schema and the
    H3-2 implementation report's explicit note on this trade-off) — encoded
    as a structured prefix on `WhatsAppOutboundSend.last_error` via
    `mark_failed`, and decoded back out via `parse_failure_category`, so the
    category is always explicit and machine-readable, never inferred from
    `attempt_count`, age, or `status` alone.
    """

    NOT_SENT = "NOT_SENT"
    CONFIRMED_REJECTED_RETRYABLE = "CONFIRMED_REJECTED_RETRYABLE"
    CONFIRMED_REJECTED_TERMINAL = "CONFIRMED_REJECTED_TERMINAL"


# The only two categories `mark_failed` (and, eventually, a not-yet-built
# retry-orchestration primitive) may ever treat as safely auto-retryable —
# see `SendFailureCategory`'s own docstring and the design doc's governing
# principle ("automatic retry is safe only when we have positive evidence
# Meta did not accept the message"). AMBIGUOUS outcomes never appear here —
# they never reach `mark_failed` at all.
RETRYABLE_SEND_FAILURE_CATEGORIES: frozenset[SendFailureCategory] = frozenset(
    {SendFailureCategory.NOT_SENT, SendFailureCategory.CONFIRMED_REJECTED_RETRYABLE}
)
