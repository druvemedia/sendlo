"""auth-service configuration.

Extends the shared `BaseServiceSettings` with fields specific to this
service. All values are sourced from environment variables / `.env` — never
hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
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
    otp_max_per_day_per_identifier: int = Field(default=5, alias="OTP_MAX_PER_DAY_PER_IDENTIFIER")
    otp_max_per_day_per_ip: int = Field(default=20, alias="OTP_MAX_PER_DAY_PER_IP")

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


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for auth-service."""
    return Settings()
