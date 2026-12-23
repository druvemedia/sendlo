"""Domain enums specific to webhook-service."""

from enum import StrEnum


class ProcessingStatus(StrEnum):
    """Transactional outbox state for a received webhook event.

    `events` doubles as the outbox table: the webhook handler inserts a row
    as part of the same DB transaction that acknowledges Meta's request
    (PENDING), and a background worker (Milestone 6) polls for PENDING rows,
    publishes them to RabbitMQ, and marks them PUBLISHED/FAILED. This avoids
    the classic failure mode of "DB commit succeeded, message broker publish
    didn't" (or vice versa) that a direct publish-in-the-request-handler
    would risk.

    HELD (WA-3, WhatsApp only): the number's owner has it disconnected. The
    event is kept, without retries, and released in order once the same account
    is connected again.

    EXPIRED (WA-3): it stayed undelivered for the whole retention period
    (`WHATSAPP_HELD_RETENTION_DAYS`). The content is deleted; the row only
    records that something arrived. Never published or requeued.
    """

    PENDING = "PENDING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    HELD = "HELD"
    EXPIRED = "EXPIRED"
