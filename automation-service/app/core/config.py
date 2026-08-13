"""automation-service configuration.

Extends the shared `BaseServiceSettings` with fields specific to this
service (e.g. the instagram-service base URL it calls to send DMs). All
values are sourced from environment variables / `.env`.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="automation-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="automation", alias="POSTGRES_SCHEMA")

    instagram_service_base_url: str = Field(
        default="http://instagram-service:8000", alias="INSTAGRAM_SERVICE_BASE_URL"
    )
    comment_events_queue: str = Field(
        default="comment_events", alias="COMMENT_EVENTS_QUEUE"
    )

    # --- Access control (Milestone 10) ---
    # Lets Instagram-connection gating be disabled for dev/demo without a
    # code change; the account-level checks (email/phone/credential) are
    # always enforced.
    require_instagram_connection: bool = Field(default=True, alias="REQUIRE_INSTAGRAM_CONNECTION")
    capability_events_queue: str = Field(default="capability_events", alias="CAPABILITY_EVENTS_QUEUE")

    # Follow to Get Link (FOLLOW_GATE step type): no longer an env-var flag
    # as of Follow Gate / Phase 2 — publishing a workflow containing a
    # FOLLOW_GATE step is now gated by the creator's plan entitlement
    # (Plan.features["workflow"]["follow_gate"], propagated through the
    # entitlement cache), not a deployment-wide switch. See
    # workflow_validation.py's `_validate_follow_gate_availability`.


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for automation-service."""
    return Settings()
