"""notification-service configuration.

Notification Platform project. Owns the `notification` Postgres schema —
templates/versions, rules, deliveries, campaigns, preferences, device
tokens, in-app notifications (see `app/models/`). Consumes existing domain
events off `sendlo.events` and existing internal read APIs from other
services; publishes no new domain events of its own (see
`docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md` §4). Push provider
config (APNs/FCM/VAPID) is added in Gate 5 — not present yet.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="notification-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="notification", alias="POSTGRES_SCHEMA")

    default_page_size: int = Field(default=25, alias="DEFAULT_PAGE_SIZE")
    max_page_size: int = Field(default=100, alias="MAX_PAGE_SIZE")

    # Gate 2: the queue `notification-event-consumer` binds to the fixed
    # routing-key allowlist documented in the plan's §7.
    notification_events_queue: str = Field(default="notification_events", alias="NOTIFICATION_EVENTS_QUEUE")

    # Poll intervals for the two DB-polling workers (plan §7/§17) — tunable
    # without a code change.
    notification_scheduled_poll_interval_seconds: int = Field(
        default=900, alias="NOTIFICATION_SCHEDULED_POLL_INTERVAL_SECONDS"
    )
    notification_dispatch_poll_interval_seconds: int = Field(
        default=15, alias="NOTIFICATION_DISPATCH_POLL_INTERVAL_SECONDS"
    )
    # How many dispatchable rows the dispatch worker pulls per tick, per
    # channel — bounds a single poll's work, plan §13.
    notification_dispatch_batch_size: int = Field(default=50, alias="NOTIFICATION_DISPATCH_BATCH_SIZE")
    # Exponential backoff schedule (seconds) per plan §13: attempt 1
    # immediate, 2 after 1 minute, 3 after 5 minutes, 4 after 30 minutes, 5
    # (final) after 2 hours, then permanently FAILED. `backoff[N]` is the
    # delay before attempt N+1, applied after attempt N (1-indexed) fails
    # retryably — `DeliveryDispatchService` reads `backoff[delivery.
    # attempts]` right after incrementing `attempts` for the attempt that
    # just failed. `backoff[0]` (0s) is never actually read this way — the
    # first attempt is always immediate via a NULL `next_retry_at` — but is
    # kept in the list so this setting reads as the complete, literal
    # 5-attempt schedule documented in the plan (0/1min/5min/30min/2hr).
    notification_retry_backoff_seconds: list[int] = Field(
        default=[0, 60, 300, 1800, 7200], alias="NOTIFICATION_RETRY_BACKOFF_SECONDS"
    )

    # Gate 2: notification-service's OWN SMTP config — deliberately a
    # separate credential set from auth-service's, never shared across a
    # service boundary (same convention as every other per-service
    # credential in this repo, e.g. each service's own
    # `ADMIN_SERVICE_CREDENTIAL` copy). See plan §17 open decision #1 on
    # whether this should eventually be a distinct relay/from-address from
    # auth-service's OTP mail — using the same dev values for now.
    smtp_host: str = Field(default="localhost", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str = Field(default="", alias="SMTP_USERNAME")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="notifications@sendlo.app", alias="SMTP_FROM_EMAIL")
    smtp_use_tls: bool = Field(default=True, alias="SMTP_USE_TLS")

    # Used to build in-template links (e.g. `{{dashboard_url}}`) — not a
    # secret, just where the frontend lives.
    frontend_base_url: str = Field(default="https://app.sendlo.app", alias="FRONTEND_BASE_URL")

    # Gate 2: resolves `recipient_user_id` -> email/phone at dispatch time
    # via auth-service's new `GET /internal/users/{id}/contact-info` — a
    # plain peer-service call (`build_service_auth_dependency`), not routed
    # through admin-service.
    auth_service_url: str = Field(default="http://auth-service:8000", alias="AUTH_SERVICE_URL")
    service_call_timeout_seconds: float = Field(default=10.0, alias="SERVICE_CALL_TIMEOUT_SECONDS")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for notification-service."""
    return Settings()
