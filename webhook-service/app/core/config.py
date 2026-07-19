"""webhook-service configuration.

Extends the shared `BaseServiceSettings` with Meta webhook verification
fields. All values are sourced from environment variables / `.env` — never
hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="webhook-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="webhook", alias="POSTGRES_SCHEMA")

    meta_verify_token: str = Field(default="change-me", alias="META_VERIFY_TOKEN")
    meta_app_secret: str = Field(default="", alias="META_APP_SECRET")
    comment_events_queue: str = Field(
        default="comment_events", alias="COMMENT_EVENTS_QUEUE"
    )

    # --- Outbox worker (Milestone 6) ---
    outbox_poll_interval_seconds: float = Field(default=2.0, alias="OUTBOX_POLL_INTERVAL_SECONDS")
    outbox_batch_size: int = Field(default=50, alias="OUTBOX_BATCH_SIZE")
    outbox_max_publish_attempts: int = Field(default=8, alias="OUTBOX_MAX_PUBLISH_ATTEMPTS")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for webhook-service."""
    return Settings()
