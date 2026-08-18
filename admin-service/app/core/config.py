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

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="admin-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="admin", alias="POSTGRES_SCHEMA")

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


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for admin-service."""
    return Settings()
