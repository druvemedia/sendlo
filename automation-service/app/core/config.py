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

    # --- Follow to Get Link (FOLLOW_GATE step type) ---
    # Off by default. Publishing a workflow containing a FOLLOW_GATE step is
    # rejected while this is off — see workflow_validation.py's
    # `_validate_follow_gate_availability`. The rollout recommendation
    # (see instagram-service's `follow_verification.py` module docstring)
    # is: enable only in staging against a real Meta test account first,
    # and watch for how often verification comes back CONSENT_REQUIRED,
    # before enabling for real creators.
    instagram_follow_gate_enabled: bool = Field(default=False, alias="INSTAGRAM_FOLLOW_GATE")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for automation-service."""
    return Settings()
