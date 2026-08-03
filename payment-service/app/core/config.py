"""payment-service configuration.

Extends the shared `BaseServiceSettings` with Razorpay credentials and
checkout/subscription/outbox tuning. All values are sourced from
environment variables / `.env` — never hardcode secrets or business
constants (e.g. `subscription_total_count`) in code.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings

# Free tier has no `plans` row (see Plan model docstring — "Free" is
# represented as "no non-terminal Subscription exists", not a fake
# amount=0 Plan). These are the fallback limits/features GET /plans/current,
# GET /billing/status, and the GET /plans catalog's synthesized Free entry
# all use when a caller has no current subscription. Not `Field`-driven
# from the environment (unlike Razorpay credentials or tuning knobs) since
# these are product-catalog data, same category as `seed_plans.py`'s
# `_PLANS` list — edited in code, not per-deployment config.
#
# Vocabulary (Payment Service 2.0.1): `-1` in limits means unlimited;
# features are grouped by domain, matching every real seeded Plan's shape.
DEFAULT_FREE_TIER_LIMITS: dict = {
    "accounts": 1,
    "automations": 3,
    "workflow_steps": 5,
    "message_templates": 10,
    "active_workflows": 3,
    "monthly_messages": 1000,
    "monthly_comments": 1000,
    "monthly_dm": 1000,
}
DEFAULT_FREE_TIER_FEATURES: dict = {
    "instagram": {"enabled": True, "interactive_buttons": True, "public_reply": True, "hide_comment": True},
    "workflow": {"builder": True, "wait_step": True, "media_specific_automation": False},
    "branding": {
        "watermark": {
            "enabled": True, "type": "text", "text": "Powered by Sendlo", "image": None,
            "position": "footer", "opacity": 30, "size": "small",
        }
    },
    "support": {"priority": False},
}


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
    # How long a PAST_DUE subscription (AUTO or MANUAL) keeps
    # subscription_active=True in EntitlementChangedEvent after
    # current_period_end passes, before the worker expires it for real.
    subscription_grace_period_days: int = Field(default=3, alias="SUBSCRIPTION_GRACE_PERIOD_DAYS")
    # A MANUAL subscription's checkout order that's never paid — the row
    # stays PENDING and occupies the one-non-terminal-subscription-per-user
    # slot until subscription_worker's sweep abandons it after this window.
    manual_checkout_abandon_minutes: int = Field(default=60, alias="MANUAL_CHECKOUT_ABANDON_MINUTES")

    # --- Free tier fallback (see DEFAULT_FREE_TIER_LIMITS/FEATURES above) ---
    free_tier_limits: dict = Field(default=DEFAULT_FREE_TIER_LIMITS)
    free_tier_features: dict = Field(default=DEFAULT_FREE_TIER_FEATURES)


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for payment-service."""
    return Settings()
