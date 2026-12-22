"""`gmb.gmb_event_outbox`: the transactional outbox for gmb-service's outcome events (Unified
Notifications Phase 1).

The API process and most gmb workers hold no RabbitMQ connection, and an outcome (a reply
confirmed on Google, a scheduled post published or failed) must not be announced unless its own
transaction commits. So the outcome's transaction inserts a row here, and the separate
`gmb-event-publisher` process (`app/workers/gmb_event_publisher.py`) drains PENDING rows onto
`sendlo.events`. Same pattern as review-service's `review_outbox` and webhook-service's outbox.

Rows carry identifiers only (the event payload), never review, reply or post text: Google's
Business Profile content policy applies to that text, and nothing here needs it. PUBLISHED rows
are pruned by the publisher after `GMB_EVENT_OUTBOX_RETENTION_DAYS`.

`status` is a plain string (PENDING / PUBLISHED / FAILED), like the other gmb status columns.
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

OUTBOX_PENDING = "PENDING"
OUTBOX_PUBLISHED = "PUBLISHED"
OUTBOX_FAILED = "FAILED"


class GmbEventOutbox(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_event_outbox"

    # == the `EVENT_REGISTRY` key == the RabbitMQ routing key.
    event_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # `event.model_dump(mode="json")`, event_id included, so a republish keeps the same event_id.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Owner of the event (payload `user_id`), kept as a column for the account-deletion purge.
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=OUTBOX_PENDING, server_default=OUTBOX_PENDING
    )
    publish_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # The publisher's sweep: due PENDING rows, oldest first.
        Index("ix_gmb_event_outbox_pending", "created_at", postgresql_where=text("status = 'PENDING'")),
        # The publisher's prune of old PUBLISHED rows.
        Index("ix_gmb_event_outbox_published_at", "published_at", postgresql_where=text("status = 'PUBLISHED'")),
        Index("ix_gmb_event_outbox_user_id", "user_id"),
    )
