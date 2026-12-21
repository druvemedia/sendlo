"""Task 16: Google Business Profile Performance data, as Google reported it.

Google's policy lets a project keep Business Profile API Content for at most 30 calendar days. So:

  * only raw values are stored: one row per location, metric and day (`gmb_performance_daily`), and Google's own monthly
    figure per search term (`gmb_performance_keywords`). Totals, percentages, comparisons and combined views are worked
    out when a request is answered and are never stored;
  * every row carries `expires_at` (`fetched_at` + `Settings.gmb_performance_retention_days`). Expired rows are never
    read, and `profile_retention_worker` deletes them whether or not the sync is running;
  * the whole window is replaced on every sync, so history older than 30 days is content fetched recently, not content
    kept for longer;
  * the rows of a location are deleted when its Google account is disconnected, deleted or moved to another Sendlo user.

Written only by `performance_sync_service.py`.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin

_LOCATION_FK = f"{Base.metadata.schema}.gmb_locations.id"


class GmbPerformanceDaily(Base):
    __tablename__ = "gmb_performance_daily"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(_LOCATION_FK, ondelete="CASCADE"), primary_key=True
    )
    metric: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: Google's own day for the location. Used as given, never converted.
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    #: NULL: Google returned the day without a value, which in its JSON format means 0. A day Google didn't return has
    #: no row at all, and is shown as unknown.
    value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_gmb_performance_daily_expires_at", "expires_at"),)


class GmbPerformanceKeyword(Base):
    __tablename__ = "gmb_performance_keywords"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(_LOCATION_FK, ondelete="CASCADE"), nullable=False
    )
    #: First day of the month.
    month: Mapped[date] = mapped_column(Date, nullable=False)
    keyword: Mapped[str] = mapped_column(String(512), nullable=False)
    #: Exactly one is set: the number of impressions, or the threshold Google gives instead of a small number
    #: ("fewer than N").
    value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    threshold: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("gmb_location_id", "month", "keyword", name="uq_gmb_performance_keywords_location_month_term"),
        Index("ix_gmb_performance_keywords_expires_at", "expires_at"),
    )


class GmbPerformanceSync(Base, TimestampMixin):
    """Schedule and outcome of the performance sync, one row per location. Holds no Google content except the last
    day Google had data for."""

    __tablename__ = "gmb_performance_sync"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(_LOCATION_FK, ondelete="CASCADE"), primary_key=True
    )
    #: `GmbPerformanceSyncStatus`; the outcome of the latest attempt.
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING", server_default="PENDING")
    #: Short code for a failed attempt, e.g. `rate_limited`. Never Google's text.
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data_through: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    keywords_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Attempts in a row that failed for a reason worth retrying soon; sets the delay before the next one.
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_gmb_performance_sync_next_run_at", "next_run_at"),)
