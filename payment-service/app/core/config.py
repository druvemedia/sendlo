"""payment-service configuration.

Extends the shared `BaseServiceSettings` with Razorpay credentials and
checkout/subscription/outbox tuning. All values are sourced from
environment variables / `.env` — never hardcode secrets or business
constants (e.g. `subscription_total_count`) in code.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="payment-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="payment", alias="POSTGRES_SCHEMA")

    # --- Razorpay ---
    razorpay_key_id: str = Field(default="", alias="RAZORPAY_KEY_ID")
    razorpay_key_secret: str = Field(default="", alias="RAZORPAY_KEY_SECRET")
    razorpay_webhook_secret: str = Field(default="", alias="RAZORPAY_WEBHOOK_SECRET")
    razorpay_base_url: str = Field(default="https://api.razorpay.com/v1", alias="RAZORPAY_BASE_URL")

    # Max billing cycles Razorpay allows on a subscription — its API has no
    # literal "no end date" option, so this is a large sentinel meaning
    # "renews until cancelled". Always read from here, never a literal in
    # code (see plan deviation #13).
    subscription_total_count: int = Field(default=1200, alias="SUBSCRIPTION_TOTAL_COUNT")

    # --- Checkout idempotency/rate-limiting ---
    checkout_idempotency_ttl_seconds: int = Field(default=86400, alias="CHECKOUT_IDEMPOTENCY_TTL_SECONDS")
    checkout_lock_ttl_seconds: int = Field(default=60, alias="CHECKOUT_LOCK_TTL_SECONDS")
    checkout_rate_limit_per_minute: int = Field(default=10, alias="CHECKOUT_RATE_LIMIT_PER_MINUTE")

    # --- Outbox worker ---
    outbox_poll_interval_seconds: float = Field(default=2.0, alias="OUTBOX_POLL_INTERVAL_SECONDS")
    outbox_batch_size: int = Field(default=50, alias="OUTBOX_BATCH_SIZE")
    outbox_max_publish_attempts: int = Field(default=8, alias="OUTBOX_MAX_PUBLISH_ATTEMPTS")

    # --- Subscription worker (missed-webhook reconciliation + period-end
    # cancellation enforcement) ---
    subscription_worker_poll_interval_seconds: float = Field(
        default=300.0, alias="SUBSCRIPTION_WORKER_POLL_INTERVAL_SECONDS"
    )
    subscription_reconcile_grace_minutes: int = Field(
        default=60, alias="SUBSCRIPTION_RECONCILE_GRACE_MINUTES"
    )


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for payment-service."""
    return Settings()
