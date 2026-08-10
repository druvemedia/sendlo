"""analytics-service configuration.

Extends the shared `BaseServiceSettings` with the event-consumer worker,
aggregation worker, DAU/WAU/MAU activity allowlist, and the
`ADMIN_USER_IDS`-free platform-analytics posture (see
`app/api/v1/platform_analytics.py`'s module docstring for why no admin
allowlist/role setting exists here at all).
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="analytics-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="analytics", alias="POSTGRES_SCHEMA")

    # --- Event consumer worker ---
    event_consumer_queue: str = Field(default="analytics-service.raw_events", alias="EVENT_CONSUMER_QUEUE")

    # --- Aggregation worker ---
    aggregation_poll_interval_seconds: float = Field(
        default=3600.0, alias="AGGREGATION_POLL_INTERVAL_SECONDS"
    )
    # How many full UTC days back of `raw_events` the worker will (re-)roll
    # up on each pass, counting back from "yesterday" (today's day is never
    # aggregated — it isn't over yet). >1 lets a late-arriving event (a
    # redelivered message, a backfill) still get folded into an already-
    # computed day the next time the worker runs, since aggregation is a
    # full recompute-and-upsert of that day, never an incremental add.
    aggregation_lookback_days: int = Field(default=3, alias="AGGREGATION_LOOKBACK_DAYS")

    # --- Client-side product event ingestion (POST /api/v1/analytics/events) ---
    client_event_rate_limit_per_minute: int = Field(
        default=120, alias="CLIENT_EVENT_RATE_LIMIT_PER_MINUTE"
    )
    client_event_batch_max_size: int = Field(default=50, alias="CLIENT_EVENT_BATCH_MAX_SIZE")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for analytics-service."""
    return Settings()
