"""The `whatsapp.whatsapp_unmatched_statuses` table (WA-1, H4): a delivery/
read/failure status webhook that arrived for a `wa_message_id` this service
hasn't persisted a `ConversationMessage` row for yet.

This is a genuine race, not an error: the status-webhook pipeline
(webhook-service -> outbox -> RabbitMQ -> `whatsapp_inbound_consumer`) and
the send path (`ConversationService.send_reply`, a synchronous HTTP request)
are entirely independent of each other. Meta's own status webhook for a
message we just sent can, in principle, reach and be processed by the
consumer before `send_reply`'s own commit lands. Before this table existed,
`ConversationMessageRepository.apply_status_update` simply discarded such a
status (`get_by_wa_message_id` returning `None`) — permanently: the queue
consumer acks it either way (nothing raises), so it's gone, and the message
row, once created moments later, was stuck forever at whatever status
`send_reply` set inline (`SENT`), never receiving the DELIVERED/READ update
that had already arrived.

Rows here are parked only transiently: `ConversationMessageRepository`
reconciles them the moment a matching OUTBOUND `ConversationMessage` row is
actually created (`create_if_not_duplicate`), applying each one (in
chronological order) through the exact same monotonic-progression logic
`apply_status_update` already uses for a live update, then deleting the
consumed rows. See that repository's own docstrings for the full flow.

Deliberately NOT a generic retry/queue mechanism: no worker polls this
table, nothing here changes RabbitMQ/DLQ behavior — reconciliation is
purely inline, triggered by the one write (a new outbound message row)
that could possibly resolve it. A row that's never reconciled (a status for
a `wa_message_id` this service never actually sent — not expected in
practice, since Sendlo is the one calling the Cloud API) is harmless and
left for a future retention pass; see the WA-1 plan's H4 section for why
building that cleanup now is out of scope.
"""

from datetime import datetime

from sqlalchemy import DateTime, Enum, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import MessageStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WhatsAppUnmatchedStatus(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One delivery/read/failure status webhook parked because its message
    row didn't exist yet at the time it was processed."""

    __tablename__ = "whatsapp_unmatched_statuses"

    wa_message_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[MessageStatus] = mapped_column(
        Enum(
            MessageStatus,
            # Reuses `ConversationMessage.status`'s existing Postgres enum
            # type (created by migration e6c3a9f1b7d4) — see this table's
            # own migration for why `create_type=False` there matters.
            name="message_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    status_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Meta's `statuses[].errors[].title`/`message` on a FAILED status — same
    # best-effort field as `ConversationMessage.failed_reason`.
    failed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # The natural key for a status event (see `ConversationMessage`'s
        # own docstring): the same message legitimately produces several
        # status rows over its lifetime (sent, then delivered, then read).
        # A redelivered early status for the SAME (message, status) pair
        # must be a safe no-op, not a second parked row — mirrors
        # webhook-service's own `ux_events_whatsapp_status` index exactly.
        UniqueConstraint(
            "wa_message_id", "status", name="uq_whatsapp_unmatched_statuses_message_status"
        ),
    )
