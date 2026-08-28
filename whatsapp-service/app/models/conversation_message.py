"""The `whatsapp.conversation_messages` table: one row per message in a
`Conversation`, inbound or outbound.

`wa_message_id` is Meta's own message id (`wamid...`) — always present on
every message Meta delivers, so (unlike webhook-service's `Event`, which
serves several payload shapes with different natural-key guarantees) a
plain `NOT NULL UNIQUE` constraint is sufficient here. This is the hard
idempotency guarantee against a Meta webhook retry creating a duplicate row
— the consumer's own Redis-based dedup (`EventConsumer`) is a fast path,
not the source of truth (see `app/repositories/conversation_message_repository.py`).

`status`/`sent_at`/`delivered_at`/`read_at`/`failed_reason` (Phase 1C) are
only ever set on `direction=OUTBOUND` rows — an inbound message has no
delivery status of its own (Meta's status webhooks only ever report on
messages the business sent). A successful send only sets `status=SENT`;
`DELIVERED`/`READ`/`FAILED` are applied later, only by the status webhook
pipeline (`ConversationMessageRepository.apply_status_update`), never
optimistically by the send path itself — see that method's docstring for
the monotonic status-progression guarantee.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import MessageDirection, MessageStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class ConversationMessage(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One inbound or outbound WhatsApp message within a `Conversation`."""

    __tablename__ = "conversation_messages"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("conversations.id"), nullable=False, index=True
    )

    direction: Mapped[MessageDirection] = mapped_column(
        Enum(
            MessageDirection,
            name="message_direction_enum",
            # Must match Base.metadata.schema — see the same note on
            # instagram-service's InstagramAccount.account_type.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )

    # Meta's own message id — the idempotency guarantee (see module docstring).
    wa_message_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    message_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Extracted body for `message_type=="text"` only in this phase; null for
    # any other type (image/audio/video/document/location/interactive/...).
    text_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The normalized `WhatsAppMessageReceivedEvent` this row was persisted
    # from (JSON-serialized) — a self-contained record of what whatsapp-
    # service actually saw, useful for debugging without cross-referencing
    # webhook-service's database. NOT Meta's raw webhook body: that full
    # fidelity record already lives durably in webhook-service's
    # `webhook.events.payload` (the actual source of truth for
    # replay/audit), so it isn't duplicated here.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)

    # Meta's own send timestamp, distinct from `created_at` (this row's
    # insert time, which can lag behind if processing is delayed).
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # --- Outbound delivery status (Phase 1C) — see module docstring ---
    status: Mapped[MessageStatus | None] = mapped_column(
        Enum(
            MessageStatus,
            name="message_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Meta's `statuses[].errors[].title`/`message` on a FAILED status, best-effort.
    failed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
