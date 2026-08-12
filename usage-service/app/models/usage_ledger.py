"""`usage.usage_ledger` — the durable, append-only history of confirmed
usage consumption. Never on the enforcement hot path (that's the Redis
gate, `sendlo_shared.usage.check_and_consume`, called directly by the
producing services); this is what the atomic Redis counters can be
rebuilt from after a flush, what a creator's `GET /usage` reads from, and
what an admin's per-creator usage screen reads from.

`event_id` carries the same idempotency role `EventConsumer` already gives
every domain-event consumer in this codebase (`event_processed:{event_id}`
in Redis) - the DB-level unique constraint here is defense-in-depth for a
crash between that Redis claim and this row's commit, same reasoning as
`WorkflowExecution.event_id`'s unique constraint in instagram-service.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class UsageLedger(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "usage_ledger"

    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    usage_period_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.usage_periods.id", name="fk_usage_ledger_usage_period_id"),
        nullable=False,
    )
    # The metric-registry key (`sendlo_shared.usage.METRIC_REGISTRY`) this
    # row consumed - e.g. "monthly_dm". A row is written once per
    # registry key actually consumed, so a single DM send (which consumes
    # both `monthly_dm` and `monthly_messages` together, see
    # `resolve_consumption_keys`) produces two ledger rows sharing the same
    # `event_id` - intentional: `event_id` alone is not the row's
    # idempotency key, `(event_id, metric)` together is (see the unique
    # constraint below).
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    # Dimensions mirror analytics-service's `raw_events` shape on purpose
    # (Usage & Limits Tracking audit, "future channel/product
    # extensibility") - empty string default, not NULL, same convention.
    channel: Mapped[str] = mapped_column(String(50), nullable=False, default="", server_default="")
    channel_account_id: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The domain event name that produced this row (e.g. "dm.sent",
    # "public_reply.sent", "automation.matched") - audit/debugging context,
    # never parsed back into behavior.
    source_event_name: Mapped[str] = mapped_column(String(120), nullable=False)

    __table_args__ = (
        UniqueConstraint("event_id", "metric", name="uq_usage_ledger_event_id_metric"),
        Index("ix_usage_ledger_user_period", "user_id", "usage_period_id"),
        Index("ix_usage_ledger_occurred_at", "occurred_at"),
    )
