"""The `instagram.message_deliveries` table: one row per `AutomationMatchedEvent`
this service has agreed to act on. Serves two purposes at once (consolidated
into one table rather than two near-identical ones — see the note on merging
`refresh_tokens`/`sessions` back in Milestone 3 for the same reasoning):

  1. Idempotency: the unique constraint on `event_id` guarantees at most one
     delivery attempt-row per matched automation, even if RabbitMQ redelivers
     the same message (on top of, not instead of, `EventConsumer`'s Redis
     idempotency lock — belt and suspenders, same pattern as
     `webhook.events.payload_fingerprint`).
  2. Audit trail: a creator-facing "who got messaged, when, with what" record
     that doesn't require querying RabbitMQ or logs.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import DeliveryStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class MessageDelivery(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One DM delivery attempt (and its outcome) for a matched automation."""

    __tablename__ = "message_deliveries"

    # The triggering AutomationMatchedEvent's event_id — the idempotency key.
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)

    automation_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    instagram_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )
    # The commenter's IG-scoped user id — kept for the creator-facing audit
    # trail ("who got messaged"), but NOT what the actual send is addressed
    # to (see `comment_id` below): Meta's generic Send API `recipient:{id:
    # ...}` only works after that user has themselves DM'd the account
    # first, which is never true for a fresh commenter.
    recipient_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # The triggering comment's id. This IS what the actual Graph API call
    # addresses — Instagram's Private Reply mechanism
    # (`recipient:{comment_id:...}`) is what lets a comment-triggered
    # message succeed with no prior DM thread, valid for 7 days from the
    # comment. See `graph_client.send_dm`.
    comment_id: Mapped[str] = mapped_column(String(255), nullable=False)

    matched_keyword: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    # When the triggering comment actually happened — what `EligibilityChecker`
    # measures Meta's messaging window against, re-checked at each send
    # attempt (not just once at intake), since a rate-limited row can sit
    # PENDING long enough to fall outside the window by the time it's retried.
    comment_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    status: Mapped[DeliveryStatus] = mapped_column(
        Enum(
            DeliveryStatus,
            name="delivery_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=DeliveryStatus.PENDING,
        server_default=DeliveryStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    meta_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        UniqueConstraint("event_id", name="uq_message_deliveries_event_id"),
        # The delivery worker's polling query: "give me PENDING rows due for an attempt".
        Index("ix_message_deliveries_status", "status"),
    )
