"""The `review.review_outbox` table: the transactional outbox for `review.*`
domain events.

A `review.*` event row is inserted in the SAME transaction as the domain
change that produced it (a page view, a session start, a rating). The
separate `app/workers/review_event_publisher.py` process drains PENDING
rows onto `sendlo.events`. This is the webhook-service / payment-service
outbox pattern exactly — it is what lets the owner-facing dashboard be
built from complete, transactional data rather than from whatever RabbitMQ
happened to deliver.
"""

from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import OutboxStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class ReviewOutbox(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One pending/published `review.*` domain event."""

    __tablename__ = "review_outbox"

    # `event_name` == the `EVENT_REGISTRY` key == the RabbitMQ routing key.
    event_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # The full `event.model_dump(mode="json")` payload, correlation id
    # included (captured at enqueue time, since the worker has no request
    # context of its own).
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    processing_status: Mapped[OutboxStatus] = mapped_column(
        Enum(
            OutboxStatus,
            name="outbox_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=OutboxStatus.PENDING,
        server_default=OutboxStatus.PENDING.value,
    )
    publish_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_review_outbox_processing_status", "processing_status"),
        # RC-7: `review-retention-worker` prunes rows that have been
        # PUBLISHED longer than the configured window. PENDING / FAILED
        # rows are never in that predicate.
        Index(
            "ix_review_outbox_published_processed",
            "processed_at",
            postgresql_where=text("processing_status = 'PUBLISHED'"),
        ),
    )
