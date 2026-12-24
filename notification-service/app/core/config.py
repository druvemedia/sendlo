"""notification-service configuration.

Notification Platform project. Owns the `notification` Postgres schema —
templates/versions, rules, deliveries, campaigns, preferences, device
tokens, in-app notifications (see `app/models/`). Consumes existing domain
events off `sendlo.events` and existing internal read APIs from other
services; publishes no new domain events of its own (see
`docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md` §4). Push provider
config (APNs/FCM/VAPID, Gate 5) defaults to empty/unset — genuinely not
available in this dev environment yet (plan §17 item 5).
"""

from functools import lru_cache
from typing import Literal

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

    # Gate 5: push credentials, all environment-only, never in the database
    # or source (plan §8/§14). Every field defaults to unset — genuinely
    # not available in this dev environment (plan §17 item 5); each
    # concrete provider treats its own unset config as a retryable
    # "not configured" failure rather than crashing at startup, so the
    # service runs correctly with push simply inert until credentials are
    # supplied.
    apns_key_id: str = Field(default="", alias="APNS_KEY_ID")
    apns_team_id: str = Field(default="", alias="APNS_TEAM_ID")
    # PEM contents of the .p8 auth key, not a file path — matches this
    # repo's existing convention of secret *content* in env vars, never a
    # path into a mounted volume.
    apns_auth_key_content: str = Field(default="", alias="APNS_AUTH_KEY_CONTENT")
    apns_bundle_id: str = Field(default="", alias="APNS_BUNDLE_ID")
    apns_use_sandbox: bool = Field(default=True, alias="APNS_USE_SANDBOX")

    fcm_project_id: str = Field(default="", alias="FCM_PROJECT_ID")
    # Raw service-account JSON content (the file Firebase console
    # generates), not a path — same content-not-path convention as APNs
    # above.
    fcm_service_account_json: str = Field(default="", alias="FCM_SERVICE_ACCOUNT_JSON")

    vapid_public_key: str = Field(default="", alias="VAPID_PUBLIC_KEY")
    vapid_private_key: str = Field(default="", alias="VAPID_PRIVATE_KEY")
    # A contact `mailto:` URL, required by the Web Push VAPID spec.
    vapid_subject: str = Field(default="", alias="VAPID_SUBJECT")

    # Unified Notifications Phase 2 (E1): the one switch for push delivery, for every rule, scheduled
    # check and campaign. Off by default, so supplying the credentials above never starts push on its
    # own. While off, the rules engine writes each PUSH row SUPPRESSED (reason `PUSH_DISABLED_REASON`)
    # instead of PENDING, and the dispatcher suppresses any PUSH row still PENDING without calling a
    # provider. SUPPRESSED is terminal: nothing is retried or sent later when the switch is turned on.
    # An admin retry of a FAILED push is refused (409) and leaves the row FAILED. Email and in-app are
    # unaffected. On: push behaves exactly as before.
    notifications_push_enabled: bool = Field(default=False, alias="NOTIFICATIONS_PUSH_ENABLED")

    # M-A Phase 1: `POST /notifications/device-tokens` asks auth-service whether the access token's session
    # (`sid`) is still active, once before any write and again after the row is written but before it is
    # committed; an ended session answers 401 `SESSION_INACTIVE` and nothing is stored, and auth-service
    # unreachable answers 503 (fail closed). Off by default. Push delivery also needs this switch: see
    # `push_delivery_enabled`. GET and DELETE `/device-tokens` never call auth-service, so sign-out clean-up
    # keeps working while auth-service is down. docs/notifications/PUSH_SESSION_VALIDATION.md.
    device_registration_session_check_enabled: bool = Field(
        default=False, alias="DEVICE_REGISTRATION_SESSION_CHECK_ENABLED"
    )

    # R2: real-time in-app notification signals (`app/services/notification_realtime.py`). OFF by default. While
    # off: `POST /notifications/realtime/ticket` answers 404, the stream refuses every connection, and nothing is
    # published (no Redis connection is opened for it). REST stays the source of truth and polling keeps working
    # either way; the socket only says "something changed, refetch".
    notifications_realtime_enabled: bool = Field(default=False, alias="NOTIFICATIONS_REALTIME_ENABLED")
    # A ticket is single-use and lives this long (the socket must be opened within it).
    notifications_realtime_ticket_ttl_seconds: int = Field(
        default=30, ge=5, le=120, alias="NOTIFICATIONS_REALTIME_TICKET_TTL_SECONDS"
    )
    notifications_realtime_ticket_rate_limit_per_minute: int = Field(
        default=20, ge=1, le=600, alias="NOTIFICATIONS_REALTIME_TICKET_RATE_LIMIT_PER_MINUTE"
    )
    # The server sends `{"event":"heartbeat"}` after this long without any other message.
    notifications_realtime_heartbeat_seconds: int = Field(
        default=25, ge=5, le=120, alias="NOTIFICATIONS_REALTIME_HEARTBEAT_SECONDS"
    )
    # Every connection is closed (code 4408) after this long, so the client fetches a new ticket with a current
    # JWT. Below Nginx's 3600 s read timeout for the stream location.
    notifications_realtime_max_connection_seconds: int = Field(
        default=3300, ge=60, le=3500, alias="NOTIFICATIONS_REALTIME_MAX_CONNECTION_SECONDS"
    )
    # Open sockets per user on one API replica (several tabs and devices); more are refused (code 4429).
    notifications_realtime_max_connections_per_user: int = Field(
        default=5, ge=1, le=50, alias="NOTIFICATIONS_REALTIME_MAX_CONNECTIONS_PER_USER"
    )
    # A socket that cannot take a message within this long (a stalled client) is closed.
    notifications_realtime_send_timeout_seconds: float = Field(
        default=10.0, gt=0, le=60, alias="NOTIFICATIONS_REALTIME_SEND_TIMEOUT_SECONDS"
    )
    # Publishing is best effort: one attempt, at most this long. After a failure, publishing pauses for
    # `..._PUBLISH_COOLDOWN_SECONDS` so an unreachable Redis never slows the dispatch worker or a REST call.
    notifications_realtime_publish_timeout_seconds: float = Field(
        default=1.0, gt=0, le=10, alias="NOTIFICATIONS_REALTIME_PUBLISH_TIMEOUT_SECONDS"
    )
    notifications_realtime_publish_cooldown_seconds: float = Field(
        default=30.0, ge=0, le=600, alias="NOTIFICATIONS_REALTIME_PUBLISH_COOLDOWN_SECONDS"
    )

    # Gate 6: peer-service URLs for the three real scheduled checks — same
    # plain `get_service_caller` peer-read pattern as `auth_service_url`
    # (Gate 2), presenting the shared `admin_service_credential` as a
    # bearer token, never routed through admin-service.
    payment_service_url: str = Field(default="http://payment-service:8000", alias="PAYMENT_SERVICE_URL")
    usage_service_url: str = Field(default="http://usage-service:8000", alias="USAGE_SERVICE_URL")
    instagram_service_url: str = Field(default="http://instagram-service:8000", alias="INSTAGRAM_SERVICE_URL")

    # Gate 6: each scheduled check's own business-policy knob — "how many
    # days counts as soon" / "what percent counts as reached" — kept here
    # (not in the source service) so tuning any of them is a notification-
    # service config change, never a cross-service one. Values are the
    # implementer's own reasonable defaults, not confirmed product
    # decisions — see the plan's §17 open-decision entry for this gate.
    subscription_expiring_soon_window_days: int = Field(
        default=3, alias="SUBSCRIPTION_EXPIRING_SOON_WINDOW_DAYS"
    )
    instagram_token_expiring_soon_window_days: int = Field(
        default=3, alias="INSTAGRAM_TOKEN_EXPIRING_SOON_WINDOW_DAYS"
    )
    usage_threshold_percent: float = Field(default=80.0, alias="USAGE_THRESHOLD_PERCENT")

    # Gate 7: the campaign fan-out loop's own cadence/batch size — kept
    # separate from `notification_scheduled_poll_interval_seconds` (the
    # much slower "-soon" checks) since a campaign's audience is already
    # resolved/frozen by SENDING time, so there's no reason to wait
    # `notification_scheduled_poll_interval_seconds` between batches.
    # Matches the dispatch worker's own cadence by default. `notification_
    # campaign_batch_size` mirrors the plan's own "e.g. 500 recipients per
    # batch" proposal (§13/H2).
    notification_campaign_poll_interval_seconds: int = Field(
        default=15, alias="NOTIFICATION_CAMPAIGN_POLL_INTERVAL_SECONDS"
    )
    notification_campaign_batch_size: int = Field(default=500, alias="NOTIFICATION_CAMPAIGN_BATCH_SIZE")

    # Unified Notifications Phase 0 -------------------------------------------------------------
    # APNs provider-token reuse window. Apple accepts a token for up to 60 minutes and rejects
    # refreshing it more often than every 20 (`TooManyProviderTokenUpdates`); 50 minutes stays
    # safely inside both limits.
    apns_provider_token_ttl_seconds: int = Field(default=3000, ge=1200, le=3500, alias="APNS_PROVIDER_TOKEN_TTL_SECONDS")
    # Android: the notification channel the app creates (Phase 4 must create the same id) and
    # the FCM delivery priority. Android falls back to its default channel if the id is unknown.
    fcm_android_channel_id: str = Field(default="sendlo_default", alias="FCM_ANDROID_CHANNEL_ID")
    fcm_android_priority: Literal["high", "normal"] = Field(default="high", alias="FCM_ANDROID_PRIORITY")
    # Device registry limits.
    notification_max_devices_per_user: int = Field(default=10, ge=1, le=100, alias="NOTIFICATION_MAX_DEVICES_PER_USER")
    notification_device_register_rate_limit_per_minute: int = Field(
        default=10, ge=1, alias="NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE"
    )
    # Extra origins (besides FRONTEND_BASE_URL) an EMAIL button may link to, comma-separated,
    # e.g. "https://sendlo.app". In-app links and push deep links never leave the app.
    notification_email_link_extra_origins: str = Field(default="", alias="NOTIFICATION_EMAIL_LINK_EXTRA_ORIGINS")

    # Retention (notification-retention-worker). OFF by default; when on, DRY RUN by default
    # (counts only). Ages are measured from `created_at`.
    notification_retention_enabled: bool = Field(default=False, alias="NOTIFICATION_RETENTION_ENABLED")
    notification_retention_dry_run: bool = Field(default=True, alias="NOTIFICATION_RETENTION_DRY_RUN")
    notification_retention_read_in_app_days: int = Field(default=180, ge=1, alias="NOTIFICATION_RETENTION_READ_IN_APP_DAYS")
    notification_retention_unread_in_app_days: int = Field(
        default=365, ge=1, alias="NOTIFICATION_RETENTION_UNREAD_IN_APP_DAYS"
    )
    notification_retention_delivery_days: int = Field(default=90, ge=1, alias="NOTIFICATION_RETENTION_DELIVERY_DAYS")
    notification_retention_batch_size: int = Field(default=500, ge=1, le=5000, alias="NOTIFICATION_RETENTION_BATCH_SIZE")
    notification_retention_max_batches_per_tick: int = Field(
        default=20, ge=1, alias="NOTIFICATION_RETENTION_MAX_BATCHES_PER_TICK"
    )
    notification_retention_poll_interval_seconds: int = Field(
        default=3600, ge=60, alias="NOTIFICATION_RETENTION_POLL_INTERVAL_SECONDS"
    )

    @property
    def push_delivery_enabled(self) -> bool:
        """M-A Phase 1: push is delivered only while BOTH `NOTIFICATIONS_PUSH_ENABLED` and
        `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` are on. Without the session check a device whose session
        was ended could register its token again within the access token's lifetime and keep receiving pushes,
        so `NOTIFICATIONS_PUSH_ENABLED=true` on its own behaves exactly like off (and is logged as an error at
        start-up, `push_switch_misconfigured`). Every place that decides whether to send push reads this, never
        `notifications_push_enabled` directly."""
        return self.notifications_push_enabled and self.device_registration_session_check_enabled

    @property
    def push_requested_without_session_check(self) -> bool:
        return self.notifications_push_enabled and not self.device_registration_session_check_enabled

    @property
    def email_link_extra_origins(self) -> tuple[str, ...]:
        return tuple(o.strip() for o in self.notification_email_link_extra_origins.split(",") if o.strip())


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for notification-service."""
    return Settings()
