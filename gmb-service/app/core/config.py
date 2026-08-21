"""gmb-service configuration.

Extends the shared `BaseServiceSettings` with Google Business Profile OAuth
and API credentials. All values are sourced from environment variables /
`.env` — never hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="gmb-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="gmb", alias="POSTGRES_SCHEMA")

    # --- Google OAuth ---
    # Standard Google Cloud OAuth 2.0 client (Console -> APIs & Services ->
    # Credentials). This MUST be a client with the Business Profile API(s)
    # enabled and, separately, access to the legacy `mybusiness.googleapis.com`
    # v4 Reviews API approved via Google's Business Profile API Access
    # Request Form (see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md) — Phase 1
    # (this service) only needs OAuth + account/location discovery, which
    # does not require that approval, but the same OAuth client will be
    # reused for review sync/reply in Phase 2+, so request it early.
    gmb_client_id: str = Field(default="", alias="GMB_CLIENT_ID")
    gmb_client_secret: str = Field(default="", alias="GMB_CLIENT_SECRET")
    gmb_redirect_uri: str = Field(
        default="http://localhost:8022/api/v1/gmb/oauth/callback", alias="GMB_REDIRECT_URI"
    )

    # Three distinct Google hosts, verified against current official Google
    # documentation (see architecture doc, "Google API Findings"):
    #   - authorize: the browser-facing consent screen
    #   - token: code -> tokens, and later refresh_token -> new access_token
    #   - revoke: best-effort token revocation on disconnect
    #   - userinfo: OpenID Connect endpoint used once per connect to resolve
    #     a stable Google identity id (`sub`) + email — mirrors how
    #     instagram-service resolves `instagram_user_id` via `/me` right
    #     after token exchange.
    gmb_oauth_authorize_base_url: str = Field(
        default="https://accounts.google.com/o/oauth2/v2/auth", alias="GMB_OAUTH_AUTHORIZE_BASE_URL"
    )
    gmb_oauth_token_url: str = Field(
        default="https://oauth2.googleapis.com/token", alias="GMB_OAUTH_TOKEN_URL"
    )
    gmb_oauth_revoke_url: str = Field(
        default="https://oauth2.googleapis.com/revoke", alias="GMB_OAUTH_REVOKE_URL"
    )
    gmb_userinfo_url: str = Field(
        default="https://openidconnect.googleapis.com/v1/userinfo", alias="GMB_USERINFO_URL"
    )
    # My Business Account Management API v1 — accounts.list (see
    # architecture doc §C). Distinct host from Business Information API and
    # from the legacy v4 Reviews API used starting Phase 2.
    gmb_account_management_base_url: str = Field(
        default="https://mybusinessaccountmanagement.googleapis.com/v1",
        alias="GMB_ACCOUNT_MANAGEMENT_BASE_URL",
    )
    # My Business Business Information API v1 — accounts.locations.list.
    gmb_business_information_base_url: str = Field(
        default="https://mybusinessbusinessinformation.googleapis.com/v1",
        alias="GMB_BUSINESS_INFORMATION_BASE_URL",
    )
    # `access_type=offline`+`prompt=consent` (always sent, see
    # `GoogleBusinessProfileClient.build_authorization_url`) guarantees a
    # refresh_token on every connect/reconnect, not just the first time.
    gmb_oauth_scopes: str = Field(
        default="openid email https://www.googleapis.com/auth/business.manage",
        alias="GMB_OAUTH_SCOPES",
    )
    oauth_state_expire_minutes: int = Field(default=10, alias="OAUTH_STATE_EXPIRE_MINUTES")

    # --- Post-connect redirect destinations (fixed, backend-controlled) ---
    # Same pattern and same rationale as instagram-service's
    # `instagram_connect_{web,ios,android}_redirect_url` — never a
    # client-supplied URL, so the callback can't become an open redirect.
    gmb_connect_web_redirect_url: str = Field(
        default="http://localhost:3000/gmb/callback", alias="GMB_CONNECT_WEB_REDIRECT_URL"
    )
    gmb_connect_ios_redirect_url: str = Field(
        default="sendlo://gmb/callback", alias="GMB_CONNECT_IOS_REDIRECT_URL"
    )
    gmb_connect_android_redirect_url: str = Field(
        default="sendlo://gmb/callback", alias="GMB_CONNECT_ANDROID_REDIRECT_URL"
    )

    # Fernet key encrypting `gmb_accounts.access_token`/`refresh_token` at
    # rest. The default below is a valid but PUBLIC dev-only key — generate
    # a real one per environment with:
    #   python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"
    token_encryption_key: str = Field(
        default="V4zTm4hgeHbLOGT26eR2t2PMhig0fKjBZO-w0nz-w1o=",
        alias="TOKEN_ENCRYPTION_KEY",
    )

    # A stored access token is refreshed proactively once it's within this
    # many seconds of expiry, rather than waiting for a live call to fail
    # with 401 — same "refresh before it's actually needed" posture as
    # instagram-service's token_refresh_worker, just inline (on-demand) in
    # this phase instead of a separate worker, since Phase 1 has no
    # scheduled job that would otherwise touch these tokens.
    token_refresh_before_expiry_seconds: int = Field(
        default=300, alias="TOKEN_REFRESH_BEFORE_EXPIRY_SECONDS"
    )
    # Safety cap on paginated `accounts.locations.list` calls during
    # discovery — prevents a runaway loop if Google ever returned a
    # non-terminating `nextPageToken` sequence.
    location_discovery_max_pages: int = Field(default=20, alias="LOCATION_DISCOVERY_MAX_PAGES")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for gmb-service."""
    return Settings()
