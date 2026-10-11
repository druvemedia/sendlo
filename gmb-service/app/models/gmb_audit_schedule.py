"""GMB-AUDIT-5: a location's recurring audit schedule.

WHY A TABLE: nothing in the schema describes future runs; `gmb_audits` rows are individual runs (and the
audit worker's queue). A schedule is a small Sendlo-owned definition — it holds no Google Content and may live
until cancelled.

PATTERN: every `interval_weeks` (1, 2 or 4) on one `weekday` (0 = Monday .. 6 = Sunday) at `local_time`
("HH:MM") in the IANA `time_zone`, counted from `anchor_date` (the local date the pattern was set). Slots are
computed with LOCAL-calendar arithmetic and resolved to UTC with the same DST rules as recurring post series
(`app.services.series_recurrence.resolve_occurrence`: a spring-forward gap shifts forward, a fall-back overlap
takes the first instant). The server's own time zone is never used.

EXECUTION: the audit worker's scheduler step (`GmbAuditScheduleRunner`) locks a DUE schedule row
(`FOR UPDATE SKIP LOCKED`), queues an ordinary audit tagged with (schedule_id, scheduled_for) — unique on
`gmb_audits` — and advances `next_run_at` in the SAME transaction. A retried, crashed or concurrent pass can
therefore never queue a second audit for the same slot. Pausing or cancelling withdraws a not-yet-started
queued run; a run already collecting finishes normally.

BOOKKEEPING: `last_*` mirrors the latest scheduled run (set when queued, then its outcome by the post-completion
follow-up); `consecutive_failures` drives the circuit breaker (auto-pause, reason CONSECUTIVE_FAILURES).
"""

import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

_SCHEMA = Base.metadata.schema


class GmbAuditSchedule(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_audit_schedules"

    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))

    interval_weeks: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)  # 0=Mon..6=Sun
    local_time: Mapped[str] = mapped_column(String(5), nullable=False)  # "HH:MM"
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    anchor_date: Mapped[date] = mapped_column(Date, nullable=False)

    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # NULL unless ACTIVE

    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{_SCHEMA}.gmb_audits.id", ondelete="SET NULL"), nullable=True
    )
    # QUEUED (waiting / running) | COMPLETED | PARTIAL | FAILED | SKIPPED
    last_run_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_run_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    runs_queued: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # At most one non-cancelled schedule per location.
        Index(
            "uq_gmb_audit_schedules_location_live",
            "gmb_location_id",
            unique=True,
            postgresql_where=text("status <> 'CANCELLED'"),
        ),
        Index("ix_gmb_audit_schedules_due", "status", "next_run_at"),
        Index("ix_gmb_audit_schedules_user", "user_id"),
    )
