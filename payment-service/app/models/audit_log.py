"""The `payment.audit_log` table — an immutable, queryable record of every
subscription/payment state transition, independent of RabbitMQ (a consumed/
acked message isn't itself a durable audit trail). Written synchronously,
in the same DB transaction as the state change itself. Not in the milestone
spec's literal table list — see plan deviation #10.

FK-less by design: `entity_id` points at either `subscriptions.id` or
`payments.id` depending on `entity_type`, and this table's only job is to
be a flat, append-only log — it doesn't need referential integrity to serve
that purpose, and a real FK would have to be nullable/polymorphic anyway.
"""

from sqlalchemy import Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class AuditLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "audit_log"

    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)  # "subscription" | "payment"
    entity_id: Mapped[str] = mapped_column(PG_UUID(as_uuid=False), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g. "subscription.created"
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        Index("ix_audit_log_entity_type_entity_id_created_at", "entity_type", "entity_id", "created_at"),
    )
