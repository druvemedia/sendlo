"""GMB-10G: recurring post scheduling — the series DEFINITION and its OCCURRENCES.

    GmbPostSeries (recurrence definition + content template)
      └─ GmbPostSeriesOccurrence   one SLOT, identity = (series_id, occurrence_date)
           ├─ post_id      -> a NEW, distinct GmbPostGenerationAttempt (own text + image)
           └─ schedule_id  -> the existing one-time GmbPostSchedule (10F), created only
                              after the owner APPROVES that post

Sendlo owns the recurrence: nothing recurring is ever sent to Google
(`recurrenceInfo` / `scheduledTime` are not used). Every occurrence eventually
becomes an ordinary immediate Local Post through the existing 10F worker and
10E publish path. One occurrence = one post attempt; one attempt publishes at
most once. `GmbPostSchedule` is unchanged — it stays the single executable
one-time schedule.

Recurrence is a structured pattern (no cron): `frequency_unit` DAY with
`interval_count` 1-30 (1 = daily, 2 = alternate days), or WEEK with
`interval_count` 1-4 and one or more `weekdays` (0 = Monday .. 6 = Sunday); one
`local_time` per series in the IANA `time_zone`. Dates are LOCAL-calendar dates
anchored at `start_date` (immutable). See `app.services.series_recurrence`.

The series definition is Sendlo-owned and may live indefinitely; occurrences are
materialized only inside a short rolling horizon (never the whole series), so no
Google Content retention window is extended. `consecutive_failures` /
`consecutive_unapproved` drive the circuit breaker (auto-pause).

Occurrence identity is (series_id, occurrence_date) — the LOCAL date, never a UTC
time or a row id — enforced by a unique index, so concurrent workers can never
create the same slot twice. `scheduled_for` (UTC) is derived from the local time
and zone at materialization and is the only value execution uses; `time_zone` /
`scheduled_local` / `dst_adjusted` are its snapshot (a spring-forward gap shifts
the local time forward and sets `dst_adjusted`).

`generation_lock_token` / `generation_claimed_at` make draft generation a DB
compare-and-swap claim (PENDING_GENERATION -> GENERATING), never a Redis lock.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostSeries(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_post_series"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False
    )
    # auth-service user id — no cross-schema FK (same convention as `GmbAccount.user_id`).
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    pattern_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    frequency_unit: Mapped[str] = mapped_column(String(8), nullable=False)  # DAY | WEEK
    interval_count: Mapped[int] = mapped_column(Integer, nullable=False)
    weekdays: Mapped[list[int] | None] = mapped_column(ARRAY(SmallInteger), nullable=True)  # 0=Mon..6=Sun
    local_time: Mapped[str] = mapped_column(String(5), nullable=False)  # "HH:MM"
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    max_occurrences: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Content TEMPLATE — input to each future generation, never content itself.
    topic_mode: Mapped[str] = mapped_column(String(8), nullable=False)  # AUTO | MANUAL
    topic: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    cta_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cta_action_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cta_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # GMB-12H-2: MANUAL (default) | AUTO — see `GmbPostSeriesApprovalMode`.
    approval_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="MANUAL", server_default="MANUAL")

    materialized_through_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    next_materialize_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    consecutive_unapproved: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_gmb_post_series_location_status", "gmb_location_id", "status"),
        Index("ix_gmb_post_series_status_next_materialize", "status", "next_materialize_at"),
    )


class GmbPostSeriesOccurrence(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_post_series_occurrences"

    series_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_post_series.id"), nullable=False
    )
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False
    )
    occurrence_date: Mapped[date] = mapped_column(Date, nullable=False)  # LOCAL date — the identity
    scheduled_local: Mapped[str] = mapped_column(String(16), nullable=False)  # real local "YYYY-MM-DDTHH:MM"
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # UTC
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    dst_adjusted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    status: Mapped[str] = mapped_column(String(24), nullable=False)
    pattern_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    post_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_post_generation_attempts.id"), nullable=True
    )
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_post_schedules.id"), nullable=True
    )

    generation_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    generation_lock_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    generation_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_generation_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    failure_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    failure_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # GMB-11F: the machine-readable `GmbPostGenerationBlockReason` when this slot's
    # latest generation try was refused BEFORE any AI call (no attempt row exists).
    # NULL otherwise — AI/provider/validation failures keep their existing fields.
    generation_block_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)

    __table_args__ = (
        Index("uq_gmb_post_series_occurrences_series_date", "series_id", "occurrence_date", unique=True),
        Index("ix_gmb_post_series_occurrences_status_scheduled_for", "status", "scheduled_for"),
        Index("ix_gmb_post_series_occurrences_series_date_desc", "series_id", occurrence_date.desc()),
        Index("ix_gmb_post_series_occurrences_post_id", "post_id"),
        Index("ix_gmb_post_series_occurrences_schedule_id", "schedule_id"),
    )


class GmbPostSeriesCreateKey(Base, UUIDPrimaryKeyMixin):
    """Idempotency record for ONE successful series creation (`Idempotency-Key` on
    `POST /gmb/locations/{id}/post-series`). See `app.services.series_idempotency`.

    Written in the SAME transaction as the series it created, so it exists exactly when that
    series does: a rolled-back create leaves no record behind (the key stays usable), and a
    committed one can always be replayed. Scope = (user_id, gmb_location_id, key_hash), unique —
    the database, not a lock, is the final guarantee that one key creates at most one series.

    `key_hash` is the SHA-256 of the key (the key itself is never stored). `response_body` is the
    exact `data` the original 200 returned, replayed verbatim (the original series id and
    snapshot — the series' current state is read with GET). Retention: kept for the life of the
    series (cascade-deleted with it); there is no purge job, and any future one must keep at least
    30 days.
    """

    __tablename__ = "gmb_post_series_create_keys"

    # auth-service user id — no cross-schema FK (same convention as `GmbPostSeries.created_by_user_id`).
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(80), nullable=False)
    series_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_post_series.id", ondelete="CASCADE"), nullable=False
    )
    response_status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    response_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("uq_gmb_post_series_create_keys_scope", "user_id", "gmb_location_id", "key_hash", unique=True),
        Index("ix_gmb_post_series_create_keys_series_id", "series_id"),
    )
