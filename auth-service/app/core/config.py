"""auth-service configuration.

Extends the shared `BaseServiceSettings` with fields specific to this
service. All values are sourced from environment variables / `.env` — never
hardcode secrets.
"""

import re
import uuid
from functools import lru_cache

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from sendlo_shared.config import BaseServiceSettings, Environment

# A valid but PUBLIC, development-only Fernet key (same convention as
# instagram/gmb/whatsapp-service's `TOKEN_ENCRYPTION_KEY` defaults). Only
# ever encrypts `auth.user_identities.provider_refresh_token`, which is
# only written when Apple Sign-In is enabled — and enabling it in
# production with this key is rejected at startup (see
# `_validate_apple_sign_in`). Generate a real one per environment with:
#   python -c "from sendlo_shared.security.encryption import generate_encryption_key as g; print(g())"
_DEV_TOKEN_ENCRYPTION_KEY = "E5R7hh6ImRMljz8iSEwSjJQ5WYby6A-Ffv7SruAwido="

# Apple Team IDs and Key IDs are both 10-character uppercase alphanumerics.
_APPLE_TEN_CHAR_ID = re.compile(r"^[A-Z0-9]{10}$")


class Settings(BaseServiceSettings):
    # Merged with BaseServiceSettings' config. A settings ValidationError's
    # text otherwise embeds the full input — every env-sourced value,
    # secrets included (APPLE_PRIVATE_KEY, JWT_SECRET_KEY, ...) — into the
    # startup crash log.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    service_name: str = Field(default="auth-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="auth", alias="POSTGRES_SCHEMA")

    # --- OTP (Milestone 9) ---
    otp_length: int = Field(default=6, alias="OTP_LENGTH")
    otp_expire_seconds: int = Field(default=300, alias="OTP_EXPIRE_SECONDS")
    otp_resend_cooldown_seconds: int = Field(default=60, alias="OTP_RESEND_COOLDOWN_SECONDS")
    otp_max_attempts: int = Field(default=5, alias="OTP_MAX_ATTEMPTS")
    # Dedicated secret for HMAC-hashing OTP codes at rest in Redis — deliberately
    # not jwt_secret_key, so a JWT secret rotation and an OTP secret rotation
    # are independent operations.
    otp_hmac_secret: str = Field(default="change-me-otp-hmac-secret", alias="OTP_HMAC_SECRET")
    # A code is needed for every sign-in, so these leave room for several
    # sign-ins a day. The IP limit is higher because mobile carriers put many
    # customers behind one address.
    otp_max_per_day_per_identifier: int = Field(default=10, alias="OTP_MAX_PER_DAY_PER_IDENTIFIER")
    otp_max_per_day_per_destination: int = Field(default=20, alias="OTP_MAX_PER_DAY_PER_DESTINATION")
    otp_max_per_day_per_ip: int = Field(default=100, alias="OTP_MAX_PER_DAY_PER_IP")

    # --- Account recovery: time allowed between proving the email address and
    # verifying the mobile number ---
    recovery_session_ttl_seconds: int = Field(default=900, alias="RECOVERY_SESSION_TTL_SECONDS")

    # --- Registration session (Milestone 9) ---
    registration_session_ttl_seconds: int = Field(
        default=1800, alias="REGISTRATION_SESSION_TTL_SECONDS"
    )
    # Dedicated secret signing registration_id tokens — separate from otp_hmac_secret.
    registration_session_secret: str = Field(
        default="change-me-registration-session-secret", alias="REGISTRATION_SESSION_SECRET"
    )

    # --- SMTP (email OTP + security notifications) ---
    smtp_host: str = Field(default="", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str = Field(default="", alias="SMTP_USERNAME")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="noreply@sendlo.app", alias="SMTP_FROM_EMAIL")
    smtp_use_tls: bool = Field(default=True, alias="SMTP_USE_TLS")

    # --- MSG91 (phone OTP delivery only — code is generated/hashed/verified by us) ---
    msg91_api_key: str = Field(default="", alias="MSG91_API_KEY")
    msg91_sender_id: str = Field(default="SENDLO", alias="MSG91_SENDER_ID")
    msg91_template_id: str = Field(default="", alias="MSG91_TEMPLATE_ID")

    # --- Google OAuth (authorization code flow) ---
    google_client_id: str = Field(default="", alias="GOOGLE_CLIENT_ID")
    google_client_secret: str = Field(default="", alias="GOOGLE_CLIENT_SECRET")
    google_redirect_uri: str = Field(default="", alias="GOOGLE_REDIRECT_URI")

    # --- Avatar storage (Profile Management) ---
    # MinIO/S3-compatible object storage — the only place `User.avatar_url`
    # images are ever hosted, including pictures whose *source* was Google
    # (see AvatarService: downloaded, validated, re-encoded, never linked
    # to Google's own CDN URL directly).
    minio_endpoint: str = Field(default="minio:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(default="sendlo", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="change-me-minio-secret", alias="MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_avatars_bucket: str = Field(default="avatars", alias="MINIO_AVATARS_BUCKET")
    # Public base URL a browser can reach the bucket through — the Nginx
    # `/avatars/` proxy in front of MinIO, so stored URLs stay under
    # Sendlo's own origin rather than exposing the MinIO container directly.
    avatar_public_base_url: str = Field(
        default="http://localhost/avatars", alias="AVATAR_PUBLIC_BASE_URL"
    )
    avatar_max_bytes: int = Field(default=5 * 1024 * 1024, alias="AVATAR_MAX_BYTES")

    # --- Provider token encryption at rest ---
    token_encryption_key: str = Field(default=_DEV_TOKEN_ENCRYPTION_KEY, alias="TOKEN_ENCRYPTION_KEY")

    # --- Sign in with Apple (native iOS, identity token + authorization code) ---
    # Off by default: while disabled, every /auth/apple/* route responds 404
    # and none of the settings below are required, so OTP/Google sign-in is
    # unaffected by missing Apple configuration.
    apple_sign_in_enabled: bool = Field(default=False, alias="APPLE_SIGN_IN_ENABLED")
    apple_team_id: str = Field(default="", alias="APPLE_TEAM_ID")
    # Comma-separated exact allow-list of accepted identity-token audiences
    # (the iOS bundle ID; a web Services ID only if a web flow is added).
    apple_client_ids: str = Field(default="", alias="APPLE_CLIENT_IDS")
    # A Sign in with Apple key created for this purpose — never the
    # `secrets/AuthKey_*.p8` file tracked in git (see
    # docs/architecture/09-security-tenancy.md). PEM contents; literal "\n"
    # sequences are accepted so the key fits a single env-var line.
    apple_key_id: str = Field(default="", alias="APPLE_KEY_ID")
    apple_private_key: str = Field(default="", alias="APPLE_PRIVATE_KEY", repr=False)
    # A native identity token is posted to the backend immediately after
    # Apple issues it; anything older than this is refused regardless of
    # its own `exp`. Also bounds the replay-protection record's lifetime.
    apple_id_token_max_age_seconds: int = Field(default=600, alias="APPLE_ID_TOKEN_MAX_AGE_SECONDS")
    # Step-up for every sensitive action (linking Apple, changing the mobile
    # number or email): a session created by a real sign-in within this window
    # is enough; an older one also needs a step-up code. The variable keeps
    # its original name so existing deployments need no change.
    apple_link_reauth_max_age_seconds: int = Field(default=600, alias="APPLE_LINK_REAUTH_MAX_AGE_SECONDS")

    # --- Account deletion (Sendlo V1.1, docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md) ---
    # OFF by default. While off, the creator-facing and public deletion
    # routes respond 404 (indistinguishable from an unknown path), so no new
    # request can be created. Admin-review and worker-facing internal routes
    # are deliberately NOT gated: a request created while the flag was on
    # must still reach a final outcome if the flag is later turned off —
    # turning a feature off must never strand a user's deletion request.
    account_deletion_enabled: bool = Field(default=False, alias="ACCOUNT_DELETION_ENABLED")
    # H1 / H-1: how long a deleted user's id stays in the account-restriction
    # snapshot after the identity is deleted (`auth.deleted_user_tombstones`).
    # Never shorter than the access-token lifetime + 5 minutes, whatever is
    # configured (see `effective_tombstone_minutes`).
    account_deletion_tombstone_minutes: int = Field(default=1440, alias="ACCOUNT_DELETION_TOMBSTONE_MINUTES")

    # Answer a repeated `/auth/refresh` (same token, same `operation_id`) with the
    # same new refresh token instead of ending the session, as long as that one
    # is unused (`AuthService.refresh`). Off (default): every reuse of a consumed
    # token ends the session. The operation is recorded either way.
    refresh_replay_enabled: bool = Field(default=False, alias="REFRESH_REPLAY_ENABLED")

    # M-A Phase 2: say which sessions ended. On: `PHONE_CHANGED`/`SESSIONS_REVOKED` carry `kept_session_id`
    # and `sessions_revoked`, and logout, refresh-token reuse, suspension, deletion and a released sign-up
    # publish `auth.session_revoked`, all recorded in `auth.session_event_outbox` with the revocation and published
    # by `auth-session-event-publisher` (retried until RabbitMQ routes them). Off (default): the events are exactly
    # as before. Turn on only after notification-service and analytics-service run the shared-lib that
    # defines them (app/services/session_revocation_events.py, docs/notifications/PUSH_SESSION_VALIDATION.md).
    session_revocation_events_enabled: bool = Field(default=False, alias="SESSION_REVOCATION_EVENTS_ENABLED")
    # `auth-session-event-publisher` (app/workers/session_event_publisher.py): how often it looks for events to
    # publish when idle, how many it takes per pass, when the backlog log turns into a warning (oldest unpublished
    # event older than this), and how often that backlog is logged.
    session_event_outbox_poll_interval_seconds: float = Field(
        default=1.0, gt=0, alias="SESSION_EVENT_OUTBOX_POLL_INTERVAL_SECONDS"
    )
    session_event_outbox_batch_size: int = Field(default=100, ge=1, alias="SESSION_EVENT_OUTBOX_BATCH_SIZE")
    session_event_outbox_stale_seconds: int = Field(default=120, ge=1, alias="SESSION_EVENT_OUTBOX_STALE_SECONDS")
    session_event_outbox_backlog_log_seconds: int = Field(
        default=60, ge=1, alias="SESSION_EVENT_OUTBOX_BACKLOG_LOG_SECONDS"
    )

    @property
    def effective_tombstone_minutes(self) -> int:
        return max(self.account_deletion_tombstone_minutes, self.access_token_expire_minutes + 5)
    # The seven gated services, asked to confirm restriction enforcement
    # before a new deletion request is accepted (audit AD-05;
    # `app/services/restriction_enforcement.py`).
    automation_service_url: str = Field(default="http://automation-service:8000", alias="AUTOMATION_SERVICE_URL")
    instagram_service_url: str = Field(default="http://instagram-service:8000", alias="INSTAGRAM_SERVICE_URL")
    notification_service_url: str = Field(default="http://notification-service:8000", alias="NOTIFICATION_SERVICE_URL")
    review_service_url: str = Field(default="http://review-service:8000", alias="REVIEW_SERVICE_URL")
    whatsapp_service_url: str = Field(default="http://whatsapp-service:8000", alias="WHATSAPP_SERVICE_URL")
    gmb_service_url: str = Field(default="http://gmb-service:8000", alias="GMB_SERVICE_URL")
    payment_service_url: str = Field(default="http://payment-service:8000", alias="PAYMENT_SERVICE_URL")
    # Lifetime of the OTP-verified public `deletion_token` (status / create /
    # cancel without a JWT, since sessions are revoked at submission).
    account_deletion_session_ttl_seconds: int = Field(default=900, alias="ACCOUNT_DELETION_SESSION_TTL_SECONDS")
    # --- V1.1.4: user-facing wording and notifications ---
    # Public status/cancel page URL put in emails. Empty → the emails say how
    # to reach it without a link (never a guessed URL).
    account_deletion_public_page_url: str = Field(default="", alias="ACCOUNT_DELETION_PUBLIC_PAGE_URL")
    account_deletion_support_contact: str = Field(default="", alias="ACCOUNT_DELETION_SUPPORT_CONTACT")
    # Timezone deadlines are shown in, in emails (pages use the viewer's own).
    account_deletion_notice_timezone: str = Field(default="Asia/Kolkata", alias="ACCOUNT_DELETION_NOTICE_TIMEZONE")
    # Final legal language is pending (final audit §7 item 1, D1): the default
    # states what is retained WITHOUT inventing periods; override per counsel.
    account_deletion_retention_notice: str = Field(
        default=(
            "Some records are kept after deletion where the law or legitimate needs require it: payment and "
            "invoice records (accounting and tax), and minimal security logs. They are kept only as long as "
            "required; the exact periods are being finalised and will be published in our privacy policy."
        ),
        alias="ACCOUNT_DELETION_RETENTION_NOTICE",
    )
    account_deletion_notification_max_attempts: int = Field(default=8, alias="ACCOUNT_DELETION_NOTIFICATION_MAX_ATTEMPTS")
    account_deletion_notification_lease_seconds: int = Field(
        default=300, alias="ACCOUNT_DELETION_NOTIFICATION_LEASE_SECONDS"
    )

    # --- Store review sign-in (Apple App Review / Google Play review) ---
    # OFF by default. While on, one account, and only that account, can sign
    # in with a fixed code instead of an SMS: the account whose id is
    # STORE_REVIEW_DEMO_USER_ID, through its number
    # `store_review.STORE_REVIEW_PHONE`, on the sign-in route only. Every
    # other number, route and policy is unchanged. See
    # docs/auth/STORE_REVIEW_DEMO_ACCOUNT.md.
    store_review_demo_enabled: bool = Field(default=False, alias="STORE_REVIEW_DEMO_ENABLED")
    store_review_demo_user_id: str = Field(default="", alias="STORE_REVIEW_DEMO_USER_ID")
    # A secret: environment only, never in the repository or a client.
    store_review_demo_otp: str = Field(default="", alias="STORE_REVIEW_DEMO_OTP", repr=False)
    # Wrong codes for the review number in 24 hours before the fixed code
    # stops working for the rest of that window (the number then gets the
    # ordinary SMS flow). Bounds guessing of a code that never changes.
    store_review_demo_max_failures_per_day: int = Field(
        default=10, alias="STORE_REVIEW_DEMO_MAX_FAILURES_PER_DAY"
    )

    @model_validator(mode="after")
    def _validate_store_review_demo(self) -> "Settings":
        """Fail at startup, never on a reviewer's sign-in, and never with the
        configured value in the message. No-op while disabled."""
        if not self.store_review_demo_enabled:
            return self
        try:
            uuid.UUID(self.store_review_demo_user_id)
        except ValueError:
            raise ValueError(
                "Store review configuration error: STORE_REVIEW_DEMO_USER_ID must be the review account's id."
            ) from None
        code = self.store_review_demo_otp
        if not (code.isascii() and code.isdigit() and len(code) == self.otp_length):
            raise ValueError(
                "Store review configuration error: STORE_REVIEW_DEMO_OTP must be exactly OTP_LENGTH digits."
            )
        if self.store_review_demo_max_failures_per_day < 1:
            raise ValueError("Store review configuration error: STORE_REVIEW_DEMO_MAX_FAILURES_PER_DAY must be positive.")
        return self

    @property
    def apple_client_id_list(self) -> list[str]:
        return [value.strip() for value in self.apple_client_ids.split(",") if value.strip()]

    @property
    def apple_private_key_pem(self) -> str:
        return self.apple_private_key.replace("\\n", "\n").strip()

    @model_validator(mode="after")
    def _validate_apple_sign_in(self) -> "Settings":
        """Fail fast at startup when Apple Sign-In is enabled but not usable,
        rather than failing on a user's first sign-in. Never includes any
        configured value in the error (WA-0 convention, whatsapp-service).
        No-op while disabled.
        """
        if not self.apple_sign_in_enabled:
            return self

        if not _APPLE_TEN_CHAR_ID.match(self.apple_team_id):
            raise ValueError("Apple Sign-In configuration error: APPLE_TEAM_ID is missing or malformed.")
        if not _APPLE_TEN_CHAR_ID.match(self.apple_key_id):
            raise ValueError("Apple Sign-In configuration error: APPLE_KEY_ID is missing or malformed.")
        if not self.apple_client_id_list:
            raise ValueError("Apple Sign-In configuration error: APPLE_CLIENT_IDS must list at least one client ID.")
        try:
            key = load_pem_private_key(self.apple_private_key_pem.encode("utf-8"), password=None)
        except (ValueError, TypeError):
            raise ValueError(
                "Apple Sign-In configuration error: APPLE_PRIVATE_KEY is missing or not a valid PEM private key."
            ) from None
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise ValueError("Apple Sign-In configuration error: APPLE_PRIVATE_KEY must be a P-256 (ES256) key.")
        if self.environment == Environment.PRODUCTION and self.token_encryption_key == _DEV_TOKEN_ENCRYPTION_KEY:
            raise ValueError(
                "Production configuration error: TOKEN_ENCRYPTION_KEY must not use the "
                "development/default value when Apple Sign-In is enabled."
            )
        if self.apple_id_token_max_age_seconds <= 0 or self.apple_link_reauth_max_age_seconds <= 0:
            raise ValueError("Apple Sign-In configuration error: max-age settings must be positive.")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for auth-service."""
    return Settings()
