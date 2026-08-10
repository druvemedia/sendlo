"""The `analytics.daily_platform_metrics` table: platform-wide daily
aggregates, precomputed by `app/workers/aggregation_worker.py` — powers
every `GET /api/v1/platform-analytics/*` endpoint. Same "channel as a
column" reasoning as `DailyWorkspaceMetric`, and the same `NOT NULL`
(`""` = "no channel") reasoning — see that model's docstring for why a
nullable dimension column would silently defeat the upsert.
"""

from datetime import date

from sqlalchemy import Date, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import UUIDPrimaryKeyMixin


class DailyPlatformMetric(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "daily_platform_metrics"

    metric_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    metric_name: Mapped[str] = mapped_column(String(100), nullable=False)
    channel: Mapped[str] = mapped_column(String(50), nullable=False, default="", server_default="")
    value: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0)
    dimensions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint(
            "metric_date", "metric_name", "channel", name="uq_daily_platform_metrics_identity"
        ),
    )
