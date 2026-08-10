"""The `analytics.daily_active_entities` table — exists solely to make
DAU/WAU/MAU correct.

Analytics Platform, Phase 1 review: unique active users CANNOT be derived
by summing single-day DAU counts across a window (100 DAU Monday + 100 DAU
Tuesday is NOT 200 WAU if the same people came back) — only a per-day,
per-workspace *presence* row lets `count(distinct workspace_id)` over a
date range answer WAU/MAU correctly. `app/workers/aggregation_worker.py`
upserts one row per `(date, workspace_id, activity_type[, channel])` it
observes in that day's `raw_events`; DAU/WAU/MAU are always read from this
table (never from `raw_events` directly on the request path, and never by
summing `daily_platform_metrics`' own daily counts).

`channel` is `NOT NULL` with `""` meaning "no channel" — NOT a nullable
column. Postgres unique constraints/`ON CONFLICT` treat every `NULL` as
distinct from every other `NULL`, so a nullable dimension column silently
defeats both the unique constraint and `on_conflict_do_nothing` the moment
two rows share the same "no channel" state (confirmed: this produced
duplicate rows in testing before this column was made non-nullable). The
repository layer (`DailyMetricsRepository`) normalizes a caller-supplied
`channel=None` to `""` before every write.
"""

from datetime import date

from sqlalchemy import Date, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import UUIDPrimaryKeyMixin


class DailyActiveEntity(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "daily_active_entities"

    activity_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    activity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    channel: Mapped[str] = mapped_column(String(50), nullable=False, default="", server_default="")

    __table_args__ = (
        UniqueConstraint(
            "activity_date",
            "workspace_id",
            "activity_type",
            "channel",
            name="uq_daily_active_entities_identity",
        ),
    )
