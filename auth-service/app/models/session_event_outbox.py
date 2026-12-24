"""`auth.session_event_outbox`: M-A Phase 2 session-ending events, stored in the
same transaction as the session revocation they announce.

A revocation must never depend on RabbitMQ, and its event must never be lost
to a broker outage. So the revocation's own commit (`SessionRepository.revoke*`
with `outbox_events=`) also inserts one row per event, and the separate
`auth-session-event-publisher` process (`app/workers/session_event_publisher.py`)
publishes them, retrying until the broker accepts and routes each one. Same
pattern as gmb-service's `gmb_event_outbox` and review-service's outbox.

Only used while `SESSION_REVOCATION_EVENTS_ENABLED` is on. Rows hold the event
payload (ids only, never contact details) and are deleted as soon as the event
is published. A row whose payload can no longer be read is kept as FAILED for
an operator; nothing is ever dropped silently.
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Identity, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

OUTBOX_PENDING = "PENDING"
OUTBOX_FAILED = "FAILED"


class SessionEventOutbox(Base):
    __tablename__ = "session_event_outbox"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Insertion order (rows written by one transaction share `created_at`): the publisher sends oldest first.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    # The event's own id: a republish after a crash keeps it, and consumers dedupe on it.
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # == the `EVENT_REGISTRY` key == the RabbitMQ routing key.
    event_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # `event.model_dump(mode="json")`.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=OUTBOX_PENDING, server_default=OUTBOX_PENDING)
    publish_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Exception class name only (never a message: it could carry a broker address).
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        # The publisher's sweep and the backlog check: PENDING rows, oldest first.
        Index("ix_session_event_outbox_pending", "seq", postgresql_where=text("status = 'PENDING'")),
    )
