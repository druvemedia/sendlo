"""`usage.usage_periods` — one row per billing period a user's usage is
being tracked against. Anchored to `Subscription.current_period_start`/
`current_period_end` (not a calendar month) for paid subscribers, so a
billing cycle that doesn't start on the 1st still resets correctly — see
`sendlo_shared.usage.usage_period_id`, which derives the Redis counter
key's period component from this same `period_start`.

`subscription_id` is nullable: a Free-tier user has no `Subscription` row
at all, so their usage period can't be anchored to one — how Free-tier
periods actually get created/rolled (a calendar-month convention, most
likely) is Phase 8's job (billing-period lifecycle), not this scaffold's.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class UsagePeriod(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "usage_periods"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    # No cross-schema FK to payment.subscriptions on purpose - services in
    # this codebase never FK across another service's schema (same
    # boundary payment-service/admin-service already respect for each
    # other's data). Correlation only, validated at write time by whichever
    # caller creates this row.
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Fast "what's this user's active period right now" lookup, maintained
    # by whichever service rolls periods forward (Phase 8) rather than
    # recomputed from period_start/period_end + now() on every read.
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        # At most one CURRENT period per user - mirrors
        # payment.subscriptions' "one non-terminal subscription per user"
        # partial-unique-index pattern. Historical (is_current=False) rows
        # are never unique-constrained; a user accumulates many over time.
        Index(
            "ux_usage_periods_user_current",
            "user_id",
            unique=True,
            postgresql_where=is_current.is_(True),
        ),
        Index("ix_usage_periods_user_period_start", "user_id", "period_start"),
    )
