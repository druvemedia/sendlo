"""The `analytics.daily_workspace_metrics` table: per-creator daily
aggregates, precomputed by `app/workers/aggregation_worker.py` from
`raw_events` — powers every `GET /api/v1/analytics/*` (creator) endpoint so
no dashboard request ever scans raw events directly.

`channel`/`channel_account_id` are both dimension columns (not a
per-channel or per-account table split) — this is what lets a creator query
"all my Instagram accounts combined" and "just this one account" from the
same table, and what lets WhatsApp show up later as another `channel`
value without a schema change (Analytics Platform, Phase 1 review point #3).

Both are `NOT NULL` with `""` meaning "not applicable" — NOT nullable
columns. Postgres unique constraints/`ON CONFLICT` treat every `NULL` as
distinct from every other `NULL`, so a nullable dimension column silently
defeats the upsert the moment two rows share the same "no channel" state
(confirmed: this produced duplicate rows instead of an upsert in testing
before these columns were made non-nullable). `DailyMetricsRepository`
normalizes caller-supplied `None` to `""` before every write.
"""

from datetime import date

from sqlalchemy import Date, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import UUIDPrimaryKeyMixin


class DailyWorkspaceMetric(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "daily_workspace_metrics"

    workspace_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    metric_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    metric_name: Mapped[str] = mapped_column(String(100), nullable=False)
    channel: Mapped[str] = mapped_column(String(50), nullable=False, default="", server_default="")
    channel_account_id: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    value: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0)
    dimensions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "metric_date",
            "metric_name",
            "channel",
            "channel_account_id",
            name="uq_daily_workspace_metrics_identity",
        ),
    )
