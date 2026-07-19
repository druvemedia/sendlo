"""instagram-service configuration.

Extends the shared `BaseServiceSettings` with Meta/Instagram Graph API
credentials. All values are sourced from environment variables / `.env` —
never hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="instagram-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="instagram", alias="POSTGRES_SCHEMA")

    # --- Meta / Instagram Graph API ---
    meta_app_id: str = Field(default="", alias="META_APP_ID")
    meta_app_secret: str = Field(default="", alias="META_APP_SECRET")
    meta_redirect_uri: str = Field(
        default="http://localhost:8002/api/v1/oauth/callback", alias="META_REDIRECT_URI"
    )
    meta_graph_api_base_url: str = Field(
        default="https://graph.facebook.com/v21.0", alias="META_GRAPH_API_BASE_URL"
    )
    meta_oauth_dialog_base_url: str = Field(
        default="https://www.facebook.com/v21.0/dialog/oauth", alias="META_OAUTH_DIALOG_BASE_URL"
    )
    meta_oauth_scopes: str = Field(
        default="instagram_basic,instagram_manage_messages,pages_show_list,"
        "pages_manage_metadata,pages_read_engagement",
        alias="META_OAUTH_SCOPES",
    )
    meta_webhook_fields: str = Field(default="comments", alias="META_WEBHOOK_FIELDS")
    oauth_state_expire_minutes: int = Field(default=10, alias="OAUTH_STATE_EXPIRE_MINUTES")

    # Fernet key encrypting `instagram_accounts.access_token` at rest. The
    # default below is a valid but PUBLIC dev-only key — generate a real one
    # per environment with:
    #   python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"
    token_encryption_key: str = Field(
        default="ELUxNYuFVg71P_NnwR0MifjvubYQyKJhJPCUmEeoNag=",
        alias="TOKEN_ENCRYPTION_KEY",
    )

    # --- DM delivery (Milestone 8) ---
    # Meta's Instagram messaging customer-service window — outside this, a
    # free-form reply to the triggering comment is not expected to succeed.
    messaging_window_hours: int = Field(default=24, alias="MESSAGING_WINDOW_HOURS")
    # Placeholder defaults, not derived from Meta's actual published limits
    # (no live Meta app in this environment to confirm them against) — tune
    # these once real traffic/quota numbers are known.
    meta_rate_limit_per_app_per_hour: int = Field(default=1000, alias="META_RATE_LIMIT_PER_APP_PER_HOUR")
    meta_rate_limit_per_page_per_hour: int = Field(default=200, alias="META_RATE_LIMIT_PER_PAGE_PER_HOUR")
    meta_rate_limit_per_creator_per_hour: int = Field(
        default=200, alias="META_RATE_LIMIT_PER_CREATOR_PER_HOUR"
    )
    delivery_poll_interval_seconds: float = Field(default=2.0, alias="DELIVERY_POLL_INTERVAL_SECONDS")
    delivery_batch_size: int = Field(default=50, alias="DELIVERY_BATCH_SIZE")
    delivery_max_attempts: int = Field(default=8, alias="DELIVERY_MAX_ATTEMPTS")
    automation_matched_queue: str = Field(
        default="automation_matched_events", alias="AUTOMATION_MATCHED_QUEUE"
    )


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for instagram-service."""
    return Settings()
