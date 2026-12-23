"""webhook-service configuration.

Extends the shared `BaseServiceSettings` with Meta webhook verification
fields. All values are sourced from environment variables / `.env` — never
hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from sendlo_shared.config import BaseServiceSettings
from sendlo_shared.enums import Environment

# Public placeholder values (code defaults, `.env.example`, test fixtures) that must never sign or verify
# production webhooks. Compared case-insensitively after stripping whitespace.
_PLACEHOLDER_META_VALUES = {
    "change-me",
    "change-me-in-production",
    "changeme",
    "local-dev-meta-app-secret",
    "local-dev-meta-verify-token",
}
# Meta lets the app owner choose the verify token freely, so a short one would be guessable.
MIN_META_VERIFY_TOKEN_LENGTH = 16


class Settings(BaseServiceSettings):
    # A failed start-up must not print the rejected values (Pydantic echoes its input by default).
    model_config = SettingsConfigDict(hide_input_in_errors=True)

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
    # After a WhatsApp number is reconnected: how many held messages are delivered per number in one pass (WA-3).
    outbox_held_release_batch_size: int = Field(default=50, ge=1, alias="OUTBOX_HELD_RELEASE_BATCH_SIZE")
    # Days, from receipt, that an undelivered message for a disconnected number is kept; then its content is deleted.
    # 90 is the approved maximum (owner's decision, 2026-12-23), so a higher value is refused.
    whatsapp_held_retention_days: int = Field(default=90, ge=1, le=90, alias="WHATSAPP_HELD_RETENTION_DAYS")

    @model_validator(mode="after")
    def _require_production_meta_secrets(self) -> "Settings":
        """Refuse to start (API, outbox worker and Alembic alike) when production has no usable Meta secrets.

        An empty `META_APP_SECRET` makes every webhook signature forgeable by anyone. Only
        `ENVIRONMENT=production` is checked, so local development and tests keep their placeholder values;
        `verify_meta_signature` separately rejects everything when the secret is empty, in every environment.
        Messages name the setting, never its value.
        """
        if self.environment != Environment.PRODUCTION:
            return self

        app_secret = self.meta_app_secret.strip()
        if not app_secret or app_secret.lower() in _PLACEHOLDER_META_VALUES:
            raise ValueError(
                "Production configuration error: META_APP_SECRET must be set to the Meta app's real secret."
            )
        verify_token = self.meta_verify_token.strip()
        if verify_token.lower() in _PLACEHOLDER_META_VALUES or len(verify_token) < MIN_META_VERIFY_TOKEN_LENGTH:
            raise ValueError(
                "Production configuration error: META_VERIFY_TOKEN must be a non-default random value of at "
                f"least {MIN_META_VERIFY_TOKEN_LENGTH} characters."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for webhook-service."""
    return Settings()
