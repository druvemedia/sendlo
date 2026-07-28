"""The `payment.webhook_events` table: raw Razorpay webhook deliveries,
doubling as the transactional outbox — identical role to webhook-service's
`Event`. Razorpay's `X-Razorpay-Event-Id` header reliability isn't confirmed
(see the plan's Open Questions), so `provider_event_id` stays nullable and
`payload_fingerprint` is the unconditional idempotency guarantee.
"""

from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ProcessingStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WebhookEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "webhook_events"

    provider_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)  # e.g. "payment.captured"
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    processing_status: Mapped[ProcessingStatus] = mapped_column(
        Enum(
            ProcessingStatus,
            name="processing_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=ProcessingStatus.PENDING,
        server_default=ProcessingStatus.PENDING.value,
    )
    publish_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("payload_fingerprint", name="uq_webhook_events_payload_fingerprint"),
        Index(
            "ux_webhook_events_provider_event_id",
            "provider_event_id",
            unique=True,
            postgresql_where=provider_event_id.is_not(None),
        ),
        Index("ix_webhook_events_processing_status", "processing_status"),
    )
