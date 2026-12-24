"""instagram-service configuration.

Extends the shared `BaseServiceSettings` with Meta/Instagram Graph API
credentials. All values are sourced from environment variables / `.env` —
never hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from sendlo_shared.config import BaseServiceSettings, reject_example_secrets


class Settings(BaseServiceSettings):
    service_name: str = Field(default="instagram-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="instagram", alias="POSTGRES_SCHEMA")

    # --- Meta / Instagram Graph API ---
    # NOTE: as of the Instagram Login migration, these must be the
    # "Instagram App ID" / "Instagram App Secret" from the Meta App
    # Dashboard's *Instagram* product page — NOT the top-level Facebook App
    # ID/Secret used by the old Facebook Login for Business flow below.
    meta_app_id: str = Field(default="", alias="META_APP_ID")
    meta_app_secret: str = Field(default="", alias="META_APP_SECRET")
    meta_redirect_uri: str = Field(
        default="http://localhost:8002/api/v1/oauth/callback", alias="META_REDIRECT_URI"
    )

    # --- LEGACY: Facebook Login for Business (commented out, kept for
    # reference only — see graph_client.py / oauth_service.py for the full
    # legacy implementation these values fed). Do not re-enable without
    # re-introducing the Page-discovery flow those files comment out. ---
    # meta_graph_api_base_url: str = Field(
    #     default="https://graph.facebook.com/v21.0", alias="META_GRAPH_API_BASE_URL"
    # )
    # meta_oauth_dialog_base_url: str = Field(
    #     default="https://www.facebook.com/v21.0/dialog/oauth", alias="META_OAUTH_DIALOG_BASE_URL"
    # )
    # meta_oauth_scopes: str = Field(
    #     default="instagram_basic,instagram_manage_messages,pages_show_list,"
    #     "pages_manage_metadata,pages_read_engagement",
    #     alias="META_OAUTH_SCOPES",
    # )

    # --- Instagram Login (Business Login for Instagram) — the only active
    # OAuth flow. Three distinct hosts are involved (see graph_client.py):
    #   - meta_oauth_dialog_base_url: the browser-facing authorization page
    #   - meta_token_exchange_base_url: the ONE-TIME code -> short-lived
    #     token POST (this host only, never used again after this call)
    #   - meta_graph_api_base_url: every versioned call (account details,
    #     follow check, webhook subscribe, messaging, comments, media).
    #     The only place that names the version. The host must stay
    #     graph.instagram.com: graph.facebook.com does not serve Instagram
    #     Login tokens. Changing or rolling back:
    #     docs/operations/runbook.md §5.12.
    meta_oauth_dialog_base_url: str = Field(
        default="https://www.instagram.com/oauth/authorize", alias="META_OAUTH_DIALOG_BASE_URL"
    )
    meta_token_exchange_base_url: str = Field(
        default="https://api.instagram.com", alias="META_TOKEN_EXCHANGE_BASE_URL"
    )
    meta_graph_api_base_url: str = Field(
        default="https://graph.instagram.com/v25.0", alias="META_GRAPH_API_BASE_URL"
    )
    # Unversioned host — Meta's documented long-lived-token exchange and
    # refresh endpoints (`/access_token`, `/refresh_access_token`) live here
    # without a version prefix, unlike every other graph.instagram.com call.
    meta_graph_api_host: str = Field(
        default="https://graph.instagram.com", alias="META_GRAPH_API_HOST"
    )
    # Renamed scopes per Meta's Jan 2025 Instagram API permission rename;
    # no `pages_*`/`instagram_basic` equivalent exists or is needed — there
    # is no Facebook Page in this flow at all.
    meta_oauth_scopes: str = Field(
        default="instagram_business_basic,instagram_business_manage_messages,"
        "instagram_business_manage_comments",
        alias="META_OAUTH_SCOPES",
    )
    # "messages" (WAIT_FOR_MESSAGE) and "messaging_postbacks" (button taps)
    # alongside the original "comments" — both verified live: subscribing a
    # real connected account to each field delivered real inbound-DM /
    # real button-tap webhooks respectively. Already-connected accounts
    # subscribed before this change need a one-off re-subscribe (see
    # app/scripts/resubscribe_webhook_fields.py); this default only takes
    # effect for future connects/reconnects.
    meta_webhook_fields: str = Field(
        default="comments,messages,messaging_postbacks", alias="META_WEBHOOK_FIELDS"
    )
    oauth_state_expire_minutes: int = Field(default=10, alias="OAUTH_STATE_EXPIRE_MINUTES")

    # --- Post-connect redirect destinations (fixed, backend-controlled —
    # never taken from client input, so the callback can't become an open
    # redirect). Chosen by the `platform` recorded on the OAuthState row at
    # /oauth/connect time. Query params appended at redirect time are just
    # `?instagram=connected` / `?instagram=failed&reason=...` — never the
    # OAuth code/token. `sendlo://instagram/callback` is the one value
    # documented consistently for both iOS and Android today (single Expo
    # scheme) — see docs/frontend-handbook/15-mobile-integration.md §15.3
    # and 03-environment-setup.md; kept as independently configurable
    # per-platform settings so a future iOS/Android divergence (e.g. a real
    # Universal Link domain) doesn't require another code change.
    instagram_connect_web_redirect_url: str = Field(
        default="http://localhost:3000/instagram/callback", alias="INSTAGRAM_CONNECT_WEB_REDIRECT_URL"
    )
    instagram_connect_ios_redirect_url: str = Field(
        default="sendlo://instagram/callback", alias="INSTAGRAM_CONNECT_IOS_REDIRECT_URL"
    )
    instagram_connect_android_redirect_url: str = Field(
        default="sendlo://instagram/callback", alias="INSTAGRAM_CONNECT_ANDROID_REDIRECT_URL"
    )

    # --- Token refresh worker ---
    # Instagram Login long-lived tokens expire in ~60 days and must be
    # actively refreshed (unlike the old Page tokens, which were effectively
    # non-expiring in practice — see the commented-out
    # `refresh_long_lived_token` docstring history in graph_client.py).
    # Meta requires a token be at least 24h old before it can be refreshed,
    # so this worker only acts on tokens inside the "refresh window" near
    # expiry, not on every poll.
    token_refresh_poll_interval_seconds: float = Field(
        default=3600.0, alias="TOKEN_REFRESH_POLL_INTERVAL_SECONDS"
    )
    token_refresh_before_expiry_days: int = Field(
        default=10, alias="TOKEN_REFRESH_BEFORE_EXPIRY_DAYS"
    )
    # After a failure that doesn't need the creator: exponential backoff (plus
    # jitter) from BASE up to MAX seconds. With these defaults 8 attempts take
    # about 30 hours; the account is then marked as needing attention and
    # tried once a day. Retries happen on a poll, so a delay shorter than the
    # poll interval means "next poll".
    token_refresh_retry_base_seconds: int = Field(
        default=1800, ge=1, alias="TOKEN_REFRESH_RETRY_BASE_SECONDS"
    )
    token_refresh_retry_max_seconds: int = Field(
        default=21600, ge=1, alias="TOKEN_REFRESH_RETRY_MAX_SECONDS"
    )
    token_refresh_max_attempts: int = Field(
        default=8, ge=1, alias="TOKEN_REFRESH_MAX_ATTEMPTS"
    )

    # --- Profile refresh worker (Foundation Sprint, Feature 1) ---
    # Deliberately separate cadence from token refresh — profile data
    # (followers, bio, picture) should update on a fixed schedule
    # regardless of where the account's 60-day token happens to be.
    profile_refresh_poll_interval_seconds: float = Field(
        default=3600.0, alias="PROFILE_REFRESH_POLL_INTERVAL_SECONDS"
    )
    profile_refresh_interval_hours: int = Field(
        default=24, alias="PROFILE_REFRESH_INTERVAL_HOURS"
    )

    # --- Media URL refresh worker ---
    # media_url/thumbnail_url are temporary, expiring Meta CDN URLs (unlike
    # permalink, which is a stable page link and never touched here) — see
    # app/workers/media_url_refresh_worker.py. No Meta-published expiry
    # timestamp exists to key off, so — same as profile refresh — this is a
    # fixed cadence, not a deadline-driven one.
    media_url_refresh_poll_interval_seconds: float = Field(
        default=3600.0, alias="MEDIA_URL_REFRESH_POLL_INTERVAL_SECONDS"
    )
    media_url_refresh_interval_hours: int = Field(
        default=20, alias="MEDIA_URL_REFRESH_INTERVAL_HOURS"
    )
    # How many media rows one worker pass fetches from Meta — each is its
    # own Graph call (no documented multi-ID batch endpoint on the
    # Instagram-Login media API surface, verified against Meta's current
    # reference docs before choosing this over batching).
    media_url_refresh_batch_size: int = Field(
        default=50, alias="MEDIA_URL_REFRESH_BATCH_SIZE"
    )
    # Deliberately separate from media_url_refresh_interval_hours: a
    # transient Graph failure (rate limit, timeout) shouldn't make a row
    # wait a full cycle to retry, but it also must not retry so fast that a
    # genuinely broken/deleted media item gets hammered every pass — see
    # `_next_due_after_failure` in the worker for how this is applied.
    media_url_refresh_failure_retry_minutes: int = Field(
        default=30, alias="MEDIA_URL_REFRESH_FAILURE_RETRY_MINUTES"
    )

    # Fernet key encrypting `instagram_accounts.access_token` at rest. The
    # default below is a valid but PUBLIC dev-only key — generate a real one
    # per environment with:
    #   python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"
    token_encryption_key: str = Field(
        default="ELUxNYuFVg71P_NnwR0MifjvubYQyKJhJPCUmEeoNag=",
        alias="TOKEN_ENCRYPTION_KEY",
    )

    # --- DM delivery (Milestone 8) ---
    # DM delivery uses Instagram's Private Reply API (`recipient:
    # {"comment_id": ...}`, see graph_client.send_dm), not the generic
    # messaging Send API — Meta documents Private Replies as valid for up
    # to 7 days (168h) after the triggering comment, not the 24h
    # customer-service window that applies to a normal back-and-forth DM
    # thread. Outside this window, the reply is not expected to succeed.
    messaging_window_hours: int = Field(default=168, alias="MESSAGING_WINDOW_HOURS")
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
    workflow_published_queue: str = Field(
        default="workflow_published_events", alias="WORKFLOW_PUBLISHED_QUEUE"
    )
    workflow_poll_interval_seconds: float = Field(default=2.0, alias="WORKFLOW_POLL_INTERVAL_SECONDS")
    workflow_batch_size: int = Field(default=50, alias="WORKFLOW_BATCH_SIZE")
    workflow_interaction_queue: str = Field(
        default="workflow_interaction_events", alias="WORKFLOW_INTERACTION_QUEUE"
    )
    # Payment Service 2.0.2: watermark_cache_consumer's queue for
    # `entitlement.changed` — same naming convention as the other
    # consumer queues above.
    watermark_events_queue: str = Field(default="watermark_events", alias="WATERMARK_EVENTS_QUEUE")

    # --- Follow to Get Link (FOLLOW_GATE step type) ---
    # Follow Gate / Phase 2: the old `instagram_follow_gate_enabled`
    # deployment-wide flag (a defense-in-depth copy of automation-service's
    # own env var) is removed — it was already dead code (never read
    # anywhere in this service beyond its own definition). Runtime
    # authorization is now the live entitlement check in
    # `WorkflowEngine._start_follow_gate` (Plan.features["workflow"]
    # ["follow_gate"], via the entitlement cache), re-checked on every
    # execution attempt, not a one-time deployment switch.
    #
    # Verification-attempt rate limits — separate from meta_rate_limit_*
    # above (Meta *send* rate limiting), see FollowGateRateLimiter's
    # module docstring.
    follow_gate_rate_limit_per_recipient_per_hour: int = Field(
        default=10, alias="FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR"
    )
    follow_gate_rate_limit_per_account_per_hour: int = Field(
        default=500, alias="FOLLOW_GATE_RATE_LIMIT_PER_ACCOUNT_PER_HOUR"
    )
    # Default applied when a FOLLOW_GATE step's own config omits
    # `max_retries` — see workflow_validation.py (automation-service) for
    # the authoring-time bounds (1-10) this must stay consistent with.
    follow_gate_default_max_retries: int = Field(default=5, alias="FOLLOW_GATE_DEFAULT_MAX_RETRIES")
    follow_gate_default_timeout_hours: int = Field(default=24, alias="FOLLOW_GATE_DEFAULT_TIMEOUT_HOURS")

    @model_validator(mode="after")
    def _reject_example_secrets_in_production(self) -> "Settings":
        """API, workers and migrations all load these settings, so none of them starts with a published secret."""
        reject_example_secrets(self, "jwt_secret_key", "admin_service_credential", "token_encryption_key")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for instagram-service."""
    return Settings()
