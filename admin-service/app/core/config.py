"""admin-service configuration.

Extends the shared `BaseServiceSettings` with: the owning-service base URLs
admin-service calls over the internal Docker network, the one-time
Super Admin bootstrap credential, and admin-JWT settings.

Admin JWTs reuse the exact same `sendlo_shared.security.jwt` code every
other service already uses, but are deliberately NOT interchangeable with
creator JWTs: `jwt_secret_key`/`jwt_audience` here are set to different
values in this service's own `.env` (never the creator-facing
`change-me-in-production` shared across auth/instagram/automation/payment/
analytics) — see `.env.example`'s comment. A creator token minted by
auth-service will fail to decode here (wrong secret), and an admin token
will fail to decode anywhere else (wrong secret + wrong audience). Two
independent trust domains, same underlying mechanism, per the Admin Panel
Phase 0 audit's Section M.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from sendlo_shared.config import BaseServiceSettings, reject_example_secrets


class Settings(BaseServiceSettings):
    service_name: str = Field(default="admin-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="admin", alias="POSTGRES_SCHEMA")

    # --- Admin JWT trust domain ---
    # `BaseServiceSettings.jwt_secret_key`/`jwt_audience` default to the
    # exact values `auth-service` (and every creator-facing service) uses
    # — fine for those services, since they're meant to accept the same
    # creator JWT, but wrong here: this docstring and .env.example both
    # document that admin JWTs must be a separate trust domain, and every
    # real deployment's own `.env` already sets distinct values (env vars
    # always win over these defaults, so this changes nothing for any
    # already-configured deployment). Without a distinct *default* too,
    # a from-scratch environment with no `.env` at all — exactly what CI
    # is, and what a fresh, not-yet-configured deployment would also be —
    # silently shares signing config with every creator-facing service,
    # so a creator JWT decodes successfully here instead of being
    # rejected. Defaults below match .env.example's own documented values.
    jwt_secret_key: str = Field(default="change-me-admin-secret-in-production", alias="JWT_SECRET_KEY")
    jwt_issuer: str = Field(default="sendlo-admin", alias="JWT_ISSUER")
    jwt_audience: str = Field(default="sendlo-admin-api", alias="JWT_AUDIENCE")

    # --- Owning-service base URLs (internal Docker network only) ---
    auth_service_url: str = Field(default="http://auth-service:8000", alias="AUTH_SERVICE_URL")
    payment_service_url: str = Field(default="http://payment-service:8000", alias="PAYMENT_SERVICE_URL")
    analytics_service_url: str = Field(default="http://analytics-service:8000", alias="ANALYTICS_SERVICE_URL")
    usage_service_url: str = Field(default="http://usage-service:8000", alias="USAGE_SERVICE_URL")
    # Super Admin Control Plane project — previously zero admin-service
    # integration existed in either service.
    automation_service_url: str = Field(default="http://automation-service:8000", alias="AUTOMATION_SERVICE_URL")
    instagram_service_url: str = Field(default="http://instagram-service:8000", alias="INSTAGRAM_SERVICE_URL")
    # Notification Platform project, Gate 2.
    notification_service_url: str = Field(default="http://notification-service:8000", alias="NOTIFICATION_SERVICE_URL")
    # GAP-1 (Review Collector Super Admin surface) — review-service had zero
    # admin-service integration before this. `/internal/review/*` is gated by
    # `ADMIN_SERVICE_CREDENTIAL`, same posture as every other client here.
    review_service_url: str = Field(default="http://review-service:8000", alias="REVIEW_SERVICE_URL")
    # The questionnaire-draft generate call runs an AI provider chain
    # synchronously inside review-service, bounded there by
    # `questionnaire_ai_chain_timeout_seconds` (default 45s) + a 5s grace
    # period = up to 50s. `service_call_timeout_seconds` (10s) would abort
    # a request review-service is still legitimately processing, so this
    # ONE route gets its own longer timeout instead of raising the shared
    # default for every other proxied call.
    review_questionnaire_generate_timeout_seconds: float = Field(
        default=60.0, alias="REVIEW_QUESTIONNAIRE_GENERATE_TIMEOUT_SECONDS"
    )
    # WhatsApp Core Feature, Phase 1C — user hard-delete saga integration
    # (deferred from Phase 1A, addressed here per that phase's own note).
    whatsapp_service_url: str = Field(default="http://whatsapp-service:8000", alias="WHATSAPP_SERVICE_URL")
    # Sendlo V1.1.3 account-deletion saga steps (first admin-service calls
    # into these two services).
    gmb_service_url: str = Field(default="http://gmb-service:8000", alias="GMB_SERVICE_URL")
    webhook_service_url: str = Field(default="http://webhook-service:8000", alias="WEBHOOK_SERVICE_URL")
    service_call_timeout_seconds: float = Field(default=10.0, alias="SERVICE_CALL_TIMEOUT_SECONDS")

    # --- Super Admin bootstrap (see app/services/bootstrap_service.py) ---
    # Both env-supplied, never DB-stored. The bootstrap path is inert the
    # moment any SUPER_ADMIN row already exists, regardless of whether
    # these are still set — so leaving them in a deployed .env after first
    # use is inert, not merely "shouldn't be used again".
    admin_bootstrap_email: str | None = Field(default=None, alias="ADMIN_BOOTSTRAP_EMAIL")
    admin_bootstrap_secret: str | None = Field(default=None, alias="ADMIN_BOOTSTRAP_SECRET")

    # --- Pagination defaults for admin list views ---
    default_page_size: int = Field(default=25, alias="DEFAULT_PAGE_SIZE")
    max_page_size: int = Field(default=100, alias="MAX_PAGE_SIZE")

    # Notification Platform project, Gate 7: a manual campaign whose
    # resolved audience exceeds this size requires an explicit
    # `confirmed: true` on `POST /campaigns/{id}/send` (409 without it) —
    # the plan's own H2-proposed default (plan §17 item 3), adopted as
    # this gate's implementation, not a separately confirmed product
    # decision; tunable here without a code change.
    campaign_confirmation_threshold: int = Field(default=100, alias="CAMPAIGN_CONFIRMATION_THRESHOLD")

    # --- Sendlo V1.1.2 account-deletion worker (`app/workers/account_deletion_worker.py`) ---
    # All lifecycle timing (deadlines, lease expiry, backoff due times) is
    # judged by the DATABASE clock; these are only durations.
    account_deletion_worker_poll_interval_seconds: float = Field(
        default=30.0, alias="ACCOUNT_DELETION_WORKER_POLL_INTERVAL_SECONDS"
    )
    account_deletion_worker_batch_size: int = Field(default=50, alias="ACCOUNT_DELETION_WORKER_BATCH_SIZE")
    # A claim older than this (no renewal) is considered abandoned and may be
    # taken over under a new token. Renewed before every step, so it must
    # comfortably exceed one step's worst case (service_call_timeout_seconds).
    account_deletion_worker_lease_seconds: int = Field(default=300, alias="ACCOUNT_DELETION_WORKER_LEASE_SECONDS")
    # Retry backoff: min(base * 2^(attempts-1), max) seconds after a failure.
    account_deletion_retry_base_seconds: int = Field(default=60, alias="ACCOUNT_DELETION_RETRY_BASE_SECONDS")
    account_deletion_retry_max_seconds: int = Field(default=6 * 3600, alias="ACCOUNT_DELETION_RETRY_MAX_SECONDS")
    # After this many failed attempts a step is DEAD (dead letter): no more
    # automatic retries, the operation is NEEDS_ATTENTION and alerts fire
    # until a SUPER_ADMIN re-arms it via POST /admin/operations/{id}/retry.
    account_deletion_max_attempts: int = Field(default=10, alias="ACCOUNT_DELETION_MAX_ATTEMPTS")
    # Alert thresholds: how far past a deadline before it counts as overdue,
    # how long an operation may run before it is "stuck", and how stale the
    # worker heartbeat may get before the health endpoint reports it down.
    account_deletion_overdue_grace_seconds: int = Field(default=3600, alias="ACCOUNT_DELETION_OVERDUE_GRACE_SECONDS")
    account_deletion_stuck_after_seconds: int = Field(default=24 * 3600, alias="ACCOUNT_DELETION_STUCK_AFTER_SECONDS")
    account_deletion_heartbeat_stale_seconds: int = Field(
        default=300, alias="ACCOUNT_DELETION_HEARTBEAT_STALE_SECONDS"
    )

    @model_validator(mode="after")
    def _reject_example_secrets_in_production(self) -> "Settings":
        """API, workers and migrations all load these settings, so none of them starts with a published secret."""
        reject_example_secrets(self, "jwt_secret_key", "admin_service_credential", "admin_bootstrap_secret")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for admin-service."""
    return Settings()
