"""`notification.processed_session_events`: the session-ending events (M-A Phase 2)
whose device-token invalidation has already been applied.

auth-service publishes these at least once (its outbox republishes an event whose
"published" mark was lost, and RabbitMQ redelivers a message whose ack was lost).
Applying one twice is not harmless: a device that signed in again in between would
be switched off by the duplicate. So the consumer records the `event_id` in the
same transaction as the invalidation and skips an id it has already recorded
(`notification_event_consumer._apply_session_end`).

Ids, event name and a timestamp only. Rows older than 30 days are pruned by the
consumer as it goes; a redelivery is never that late.
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ProcessedSessionEvent(Base):
    __tablename__ = "processed_session_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_name: Mapped[str] = mapped_column(String(100), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_processed_session_events_processed_at", "processed_at"),)
