"""The `whatsapp.whatsapp_outbound_sends` table (H3-1): the durable record
of one logical outbound-send attempt — the outbox row that makes it possible
to know "did Sendlo already try to send this" independently of whether the
Meta call, or the subsequent `ConversationMessage` insert, ever completed.

Rows are created by `ConversationService.queue_outbound_send` (the reply
API), moved between states only by `WhatsAppOutboundSendRepository`, and
delivered by `app/workers/whatsapp_outbound_worker.py`. The older
`send_reply` path does not use this table and is not reachable from any route.

Why this table exists, not an extension of `ConversationMessage`: that
table's own docstring calls `wa_message_id NOT NULL UNIQUE` "the hard
idempotency guarantee" for the *inbound* path — weakening it to nullable to
accommodate an outbound intent that doesn't have a `wamid` yet (because
Meta hasn't been called, or hasn't answered) would dilute that guarantee for
an unrelated reason. `ConversationMessage` stays "only real messages exist
here"; this table is upstream of it, exactly mirroring how `webhook.events`
sits upstream of `ConversationMessage` on the inbound side.

Idempotency authority: `UNIQUE(user_id, idempotency_key)` is the durable
source of truth for "has this logical send already been attempted" — not
Redis (see `ConversationService.send_reply`'s existing
`whatsapp_send:lock:*`/`whatsapp_send:response:*` keys, unchanged by this
phase, which remain a fast-path optimization in front of this table once a
later H3 phase wires them together).

`wa_message_id` is nullable (unlike `ConversationMessage.wa_message_id`)
because it is only known once Meta's response has actually been read — the
partial unique index below still guarantees at most one row per *known*
wamid, the same guarantee `ConversationMessage` provides for its own rows,
without forcing every `QUEUED`/`SENDING` row to fabricate a placeholder
value.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import OutboundSendStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WhatsAppOutboundSend(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One logical outbound-send attempt: durable intent through to its
    (possibly ambiguous) outcome. See module docstring."""

    __tablename__ = "whatsapp_outbound_sends"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("conversations.id"), nullable=False, index=True
    )
    # No database FK to auth.users — same reasoning as every other
    # `user_id` column in this schema (see `WhatsAppAccount.user_id`,
    # `Conversation.user_id`). Not separately indexed: the
    # `(user_id, idempotency_key)` unique constraint below already provides
    # an index usable for user_id-led lookups; a plain user_id index would
    # be redundant until a query actually needs user_id alone.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)

    # Client-supplied — the durable idempotency authority (see module
    # docstring), replacing Redis's `SETNX` lock as the source of truth
    # once a later H3 phase wires them together. Not yet referenced by
    # `send_reply` in this phase.
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)

    # The message body, stored here (not just passed through at call time)
    # so a worker — which never has the original HTTP caller around — can
    # act on a QUEUED row, and so a crash-recovery backfill of the eventual
    # `ConversationMessage` row never needs to re-derive it from anywhere
    # else.
    text_body: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[OutboundSendStatus] = mapped_column(
        Enum(
            OutboundSendStatus,
            name="outbound_send_status_enum",
            # Must match Base.metadata.schema — see the same note on
            # ConversationMessage.direction/status.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=OutboundSendStatus.QUEUED,
        server_default=OutboundSendStatus.QUEUED.value,
    )

    # Set the instant Meta's response is read (before the full
    # `ConversationMessage` row is created) — the "immediate durable wamid
    # checkpoint" the H3 design calls for. Nullable because it is unknown
    # for every QUEUED/SENDING row, and for a FAILED/UNKNOWN row where Meta
    # was never confirmed to have accepted the message.
    wa_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Set once the full ConversationMessage row exists (possibly on a later
    # pass than the one that set `wa_message_id`, if that row's creation
    # failed independently — the exact gap H4 was built to reconcile on the
    # inbound-timing side of the same problem). No cascade behavior:
    # matches every other FK in this schema (see `Conversation.whatsapp_account_id`,
    # `ConversationMessage.conversation_id`) — deletion ordering is handled
    # explicitly by callers (see `AdminPurgeService`), never by the database.
    conversation_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("conversation_messages.id"), nullable=True
    )

    # Retry/backoff bookkeeping — same shape as `Event.publish_attempts`/
    # `next_retry_at` (webhook-service) and `MessageDelivery.attempts`/
    # `next_retry_at` (instagram-service), the two existing outbox-worker
    # precedents this table's eventual worker (H3-3+) will follow.
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # When a worker last atomically claimed this row (QUEUED -> SENDING).
    # Lets a later phase detect an abandoned claim (a worker that crashed
    # mid-call) — detection only, in this phase: H3-1 implements no logic
    # that reads or acts on staleness. A stale claim must resolve to
    # UNKNOWN, never back to QUEUED — see the design doc; that rule belongs
    # to the worker (H3-3+), not the schema.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # The idempotency authority (see module docstring) — durable
        # replacement for Redis's `whatsapp_send:lock:*` key as the source
        # of truth for "has this logical send already been attempted".
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_whatsapp_outbound_sends_user_idempotency_key"
        ),
        # Partial unique index — `wa_message_id` is nullable (see module
        # docstring), so a plain UniqueConstraint would incorrectly treat
        # every NULL as distinct-but-also-not-conflicting only by SQL NULL
        # semantics; the `postgresql_where` clause makes the "at most one
        # row per KNOWN wamid" guarantee explicit rather than incidental.
        # Same pattern as `webhook.events`' four conditional unique indexes
        # and `ConversationMessage.wa_message_id`'s own (non-partial, since
        # that column is NOT NULL) unique constraint.
        Index(
            "uq_whatsapp_outbound_sends_wa_message_id",
            "wa_message_id",
            unique=True,
            postgresql_where=wa_message_id.is_not(None),
        ),
        # The eventual worker's polling query (H3-3+): "give me QUEUED rows
        # whose retry backoff has elapsed" — same shape as
        # `Event.list_due`'s `ix_events_processing_status` and
        # `MessageDelivery.list_due`'s `ix_message_deliveries_status`,
        # extended with `next_retry_at` since (unlike those two) this
        # index needs to support the backoff-window filter directly rather
        # than just the status filter.
        Index("ix_whatsapp_outbound_sends_status_next_retry_at", "status", "next_retry_at"),
    )
