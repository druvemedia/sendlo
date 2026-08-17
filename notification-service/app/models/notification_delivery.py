"""`notification.notification_deliveries` — the delivery log AND the
durable dispatch outbox, one table (plan §5). A row is created `PENDING`
the moment the rules engine (event-triggered), scheduled-poller
(check-triggered), or campaign-send (manual) decides to notify someone; the
dispatch worker polls `WHERE status IN ('PENDING','FAILED') AND
(next_retry_at IS NULL OR next_retry_at <= now())`, same DB-polling shape
as `subscription_worker`, and updates this same row through to its final
status. This IS the outbox+retry infrastructure — no second table, no
second queue hop for the actual provider-send step (plan §13).

Never stores a secret: OTP codes/reset tokens never reach this table (H4 —
OTP delivery stays in auth-service's own Redis-backed flow). `last_error`
is expected to be redaction-scrubbed by the caller before being written
here (defense-in-depth, same `AuditRedactor` concept as the admin audit
log's H6 hardening).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import Channel, DeliveryStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationDelivery(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_deliveries"

    notification_key: Mapped[str] = mapped_column(String(100), nullable=False)
    channel: Mapped[Channel] = mapped_column(
        Enum(
            Channel, name="notification_channel_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # No standalone index — `ix_notification_deliveries_recipient_created`
    # below already leads with this column, serving plain
    # `recipient_user_id` lookups via its prefix without a redundant
    # second index.
    recipient_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # Set only for a test-send (plan §6a `/templates/{id}/test-send`) — the
    # acting admin's own account, never a real end-user recipient.
    recipient_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    template_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            f"{Base.metadata.schema}.notification_template_versions.id",
            name="fk_notification_deliveries_template_version_id",
        ),
        nullable=True,
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.notification_campaigns.id", name="fk_notification_deliveries_campaign_id"),
        nullable=True,
    )
    # The source domain event's own `event_id` (EVENT-triggered) or a
    # synthetic deterministic id (SCHEDULED_CHECK-triggered, e.g.
    # "{check_name}:{entity_id}:{date}" — see plan §7) — used for the
    # DB-level idempotency guard below.
    triggering_event_id: Mapped[str | None] = mapped_column(String(150), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Gate 2: recipient-relevant fields snapshotted off the triggering
    # event at creation time, so the dispatch worker can render the fixed
    # `template_version_id`'s content later without needing the original
    # event again — see migration `f3a1c8e2b479`'s docstring.
    variables: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    status: Mapped[DeliveryStatus] = mapped_column(
        Enum(
            DeliveryStatus, name="notification_delivery_status_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=DeliveryStatus.PENDING,
        server_default=DeliveryStatus.PENDING.value,
    )
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(150), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # DB-level idempotency for event/scheduled-check-triggered sends,
        # defense-in-depth beyond the RabbitMQ consumer's own Redis lock
        # (plan §13) — a duplicate rule-match is a safe no-op insert
        # conflict, not a duplicate send.
        Index(
            "ux_notification_deliveries_event_dedup",
            "triggering_event_id", "notification_key", "channel", "recipient_user_id",
            unique=True,
            postgresql_where=triggering_event_id.is_not(None),
        ),
        # One delivery per recipient per channel per campaign.
        Index(
            "ux_notification_deliveries_campaign_dedup",
            "campaign_id", "channel", "recipient_user_id",
            unique=True,
            postgresql_where=campaign_id.is_not(None),
        ),
        # The dispatch worker's sweep query.
        Index("ix_notification_deliveries_status_retry", "status", "next_retry_at"),
        # Admin "user's notification history" + creator's in-app list.
        Index("ix_notification_deliveries_recipient_created", "recipient_user_id", "created_at"),
    )
