"""The `webhook.events` table: raw Instagram webhook events (comments AND
inbound DMs — `meta_field` distinguishes them), doubling as the
transactional outbox that hands them off to RabbitMQ (see `ProcessingStatus`).

`payload` keeps the full raw Meta payload (JSONB) exactly as received, never
normalized (WhatsApp: only the event's own part of it, see
`WHATSAPP_OWN_PAYLOAD_VERSION`) — the handful of extracted columns (`comment_id`,
`instagram_user_id`, ...) exist so common queries (idempotency check, outbox
polling, "which account is this for") don't need to unpack JSON on every
read, but `payload` stays the source of truth for replay/debugging.

Deliberately no `instagram_account_id` column: webhook-service only sees
Meta's raw `entry[].id`, and resolving it to a Sendlo account happens via
`sendlo_shared.cache.instagram_account` (instagram-service-maintained,
Redis-backed) in the Milestone 6 outbox worker, not here — see that module's
docstring for why a synchronous cross-service call doesn't belong on this
request path.

`instagram_user_id` was named `facebook_page_id` before the Instagram Login
migration — under the old Facebook Login for Business flow, `entry[].id`
really was a Facebook Page id. Instagram Login's webhook payload carries
the Instagram-scoped account id directly in that same field, so the column
was renamed to match what it actually holds (see the migration that
renamed it).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ProcessingStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

WHATSAPP_META_FIELDS = ("whatsapp_messages", "whatsapp_statuses")
# `event_version` of a WhatsApp row whose `payload` holds nothing but that row's own message or status. Version 1 rows
# hold the whole webhook POST, other customers' messages included; the retention clean-up reduces them.
WHATSAPP_OWN_PAYLOAD_VERSION = 2


class Event(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A single Instagram webhook notification, and its outbox delivery state."""

    __tablename__ = "events"

    meta_field: Mapped[str] = mapped_column(String(100), nullable=False)
    # Meta's webhook payload shape has changed across API versions before;
    # carrying a version lets a future parser branch on it instead of
    # guessing from `payload`'s contents, and lets old/new rows coexist
    # during a migration to a new shape.
    event_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    instagram_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    comment_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    media_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commenter_instagram_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    comment_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Messaging pipeline (`meta_field="messages"`) — a structurally separate
    # payload shape from comments, so these get their own columns rather
    # than reusing the comment-named ones above.
    sender_instagram_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    message_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Postback pipeline (`meta_field="messaging_postbacks"`) — a button tap.
    # Shares `sender_instagram_id` above (same meaning: who sent this
    # `messaging[]` item) but gets its own id/title/payload columns, same
    # "separate columns per payload shape" reasoning as the messaging ones.
    postback_mid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    postback_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    postback_payload: Mapped[str | None] = mapped_column(Text, nullable=True)

    # WhatsApp pipeline (`meta_field="whatsapp_messages"`) — Phase 1B,
    # inbound text messages only. A structurally different payload shape
    # from every Instagram pipeline above (`entry[].changes[].value.messages[]`
    # under `field=="messages"`, not `entry[].messaging[]`), so this gets its
    # own columns rather than reusing `sender_instagram_id`/`message_text`/
    # `meta_message_id` — same "separate columns per payload shape"
    # reasoning as the postback columns above, and deliberately avoids the
    # naming collision a shared column would create (Meta's own `field`
    # value for WhatsApp is *also* literally "messages", the same string
    # Instagram DMs already use for `meta_field` — reusing Instagram's
    # columns here would conflate two different id spaces under one name).
    whatsapp_phone_number_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    whatsapp_contact_wa_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    whatsapp_contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    whatsapp_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    whatsapp_message_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    whatsapp_message_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Meta's own send timestamp, parsed once at ingestion (unlike Instagram's
    # `_extract_commenter_username`, which re-derives a field from `payload`
    # at outbox-publish time because nothing needed it at ingestion — here,
    # the outbox worker needs this to construct `WhatsAppMessageReceivedEvent`,
    # so it's captured directly instead of re-parsing raw JSON later).
    whatsapp_message_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # WhatsApp status pipeline (`meta_field="whatsapp_statuses"`, Phase 1C)
    # — delivery/read/failed receipts for a message *we* sent. Reuses
    # `whatsapp_message_id`/`whatsapp_phone_number_id` above (the message
    # being reported on, resolved the same way) but gets its own timestamp
    # column rather than reusing `whatsapp_message_timestamp` — that column
    # means "when the message was sent"; a status event's timestamp means
    # "when this delivery/read/failure occurred", a different moment for
    # the same message, so conflating them would misrepresent one or the
    # other on read.
    whatsapp_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    whatsapp_status_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Meta's `statuses[].errors[].title`/`message` on a FAILED status,
    # parsed once at ingestion (same "capture directly, don't re-derive
    # from raw JSON later" reasoning as `whatsapp_message_timestamp` above).
    whatsapp_failed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # SHA-256 of the raw request body. Meta's webhook retries resend the
    # byte-identical payload, so this catches duplicate deliveries even for
    # event types that don't have a natural id like `comment_id` — a second,
    # content-based dedup layer alongside the `comment_id` uniqueness below.
    # Named explicitly (rather than the `unique=True` shorthand) so Alembic
    # autogenerate emits a real constraint name it can also drop on
    # downgrade — the shorthand produces an unnamed constraint that
    # generates `create_unique_constraint(None, ...)`, which is not a valid
    # argument to the matching `drop_constraint` in downgrade().
    payload_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    processing_status: Mapped[ProcessingStatus] = mapped_column(
        Enum(
            ProcessingStatus,
            name="processing_status_enum",
            # Must match Base.metadata.schema — see the same note on
            # instagram-service's InstagramAccount.account_type.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=ProcessingStatus.PENDING,
        server_default=ProcessingStatus.PENDING.value,
    )
    publish_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Populated by the Milestone 6 outbox worker on a failed publish attempt
    # — added now so that milestone doesn't need its own migration just to
    # start recording why a publish failed.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set while HELD (and kept as a record once EXPIRED): the Sendlo account that had this number when the event arrived. Released to that account
    # only, so a number that later belongs to someone else never delivers its old messages to them.
    held_for_account_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("payload_fingerprint", name="uq_events_payload_fingerprint"),
        # Meta retries webhook deliveries; this is the hard idempotency
        # guarantee (Redis in shared-lib is a fast pre-check, this is the
        # source of truth). NULL comment_ids (non-comment event types) are
        # not constrained.
        Index(
            "ux_events_comment_id",
            "comment_id",
            unique=True,
            postgresql_where=comment_id.is_not(None),
        ),
        # Same conditional-uniqueness idea as comment_id above, for the
        # messaging pipeline's natural id (Meta's `message.mid`).
        Index(
            "ux_events_meta_message_id",
            "meta_message_id",
            unique=True,
            postgresql_where=meta_message_id.is_not(None),
        ),
        # Same conditional-uniqueness idea, for the postback pipeline's
        # natural id (Meta's `postback.mid`).
        Index(
            "ux_events_postback_mid",
            "postback_mid",
            unique=True,
            postgresql_where=postback_mid.is_not(None),
        ),
        # Same conditional-uniqueness idea, for the WhatsApp message
        # pipeline's natural id (Meta's `wamid`). Scoped to
        # `meta_field='whatsapp_messages'` specifically (not just "where
        # whatsapp_message_id is not null") because a future status-event
        # pipeline will reuse this same column for a *different* natural
        # key shape (one wamid recurring across several status rows), which
        # must not collide with this uniqueness rule.
        Index(
            "ux_events_whatsapp_message_id",
            "whatsapp_message_id",
            unique=True,
            postgresql_where=(meta_field == "whatsapp_messages"),
        ),
        # WhatsApp status pipeline (Phase 1C): a status event's natural key
        # is (wa_message_id, status) — the same message legitimately
        # produces several status rows over its lifetime (sent, then
        # delivered, then read), each with a different `whatsapp_status`
        # value, so this is NOT the same uniqueness shape as the message
        # pipeline's index above (one row per wamid, period). A retried
        # delivery of the *same* status for the *same* message is still
        # caught by this.
        Index(
            "ux_events_whatsapp_status",
            "whatsapp_message_id",
            "whatsapp_status",
            unique=True,
            postgresql_where=(meta_field == "whatsapp_statuses"),
        ),
        # The outbox worker's polling query (Milestone 6): "give me PENDING rows".
        Index("ix_events_processing_status", "processing_status"),
        Index(
            "ix_events_held_for_account_id",
            "held_for_account_id",
            postgresql_where=held_for_account_id.is_not(None),
        ),
    )

    @hybrid_property
    def processed(self) -> bool:
        """True once this event has been durably handed off to RabbitMQ.

        Kept as the original spec's `processed` field name, but derived from
        `processing_status` rather than stored twice, so there is exactly
        one source of truth for delivery state.
        """
        return self.processing_status == ProcessingStatus.PUBLISHED
