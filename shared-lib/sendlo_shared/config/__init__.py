"""Base configuration shared by every Sendlo service.

Each service defines its own `Settings` subclass in `app/core/config.py` to add
service-specific fields (e.g. Meta app credentials for instagram-service), but
all common infrastructure settings (database, redis, rabbitmq, jwt, logging,
cors) live here so they are named and validated consistently everywhere.

Secrets are read exclusively from environment variables / `.env` files, never
hardcoded.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from sendlo_shared.config.example_secrets import is_example_secret, reject_example_secrets
from sendlo_shared.enums import Environment

__all__ = ["BaseServiceSettings", "get_base_settings", "is_example_secret", "reject_example_secrets"]


class BaseServiceSettings(BaseSettings):
    """Common settings every service inherits.

    Subclass this in each service's `app/core/config.py` and add fields
    specific to that service.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # A validation error otherwise prints the values it was given, and those are secrets.
        hide_input_in_errors=True,
    )

    # --- Service identity ---
    service_name: str = Field(default="sendlo-service", alias="SERVICE_NAME")
    version: str = Field(default="0.1.0", alias="SERVICE_VERSION")
    environment: Environment = Field(default=Environment.DEVELOPMENT, alias="ENVIRONMENT")
    debug: bool = Field(default=False, alias="DEBUG")

    # --- Database ---
    # Sendlo runs one physical PostgreSQL database ("sendlo") shared by all
    # services. Each service owns and migrates only its own schema
    # (`postgres_schema`), so services stay logically decoupled without the
    # operational overhead of separate databases at MVP scale. Revisit this
    # if/when a single service's write volume demands physical isolation.
    database_url: str = Field(
        default="postgresql+asyncpg://sendlo:sendlo@localhost:5432/sendlo",
        alias="DATABASE_URL",
    )
    postgres_schema: str = Field(default="public", alias="POSTGRES_SCHEMA")
    db_pool_size: int = Field(default=10, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=20, alias="DB_MAX_OVERFLOW")
    db_echo: bool = Field(default=False, alias="DB_ECHO")

    # --- Redis ---
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")

    # --- RabbitMQ ---
    rabbitmq_url: str = Field(
        default="amqp://sendlo:sendlo@localhost:5672/", alias="RABBITMQ_URL"
    )

    # --- JWT ---
    jwt_secret_key: str = Field(default="change-me-in-production", alias="JWT_SECRET_KEY")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    access_token_expire_minutes: int = Field(
        default=15, alias="ACCESS_TOKEN_EXPIRE_MINUTES"
    )
    refresh_token_expire_days: int = Field(
        default=30, alias="REFRESH_TOKEN_EXPIRE_DAYS"
    )
    jwt_issuer: str = Field(default="sendlo", alias="JWT_ISSUER")
    jwt_audience: str = Field(default="sendlo-api", alias="JWT_AUDIENCE")

    # --- Admin-service credential ---
    # Shared secret proving an inbound request to an admin-scoped endpoint
    # (e.g. payment-service's `/api/v1/internal/plans`) genuinely came from
    # admin-service, not just from inside the Docker network. Only services
    # that expose admin-scoped routes actually check this (via
    # `sendlo_shared.security.build_admin_service_auth_dependency`); it's
    # defined here, not per-service, so every service already has it
    # available without extra plumbing, same reasoning as `jwt_secret_key`.
    admin_service_credential: str = Field(
        default="change-me-in-production", alias="ADMIN_SERVICE_CREDENTIAL"
    )

    # --- Account-restriction enforcement (Sendlo V1.1, §5.7.8 fallback) ---
    # Read only by the seven gated services (API and workers) through
    # `sendlo_shared.account_restrictions`. OFF by default: then the gate
    # answers ALLOW without any call, so this code ships dark. Must be ON in
    # all seven services before auth-service's ACCOUNT_DELETION_ENABLED is.
    account_restriction_enforcement_enabled: bool = Field(
        default=False, alias="ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED"
    )
    account_restriction_auth_url: str = Field(
        default="http://auth-service:8000", alias="ACCOUNT_RESTRICTION_AUTH_URL"
    )
    account_restriction_refresh_seconds: float = Field(default=15.0, alias="ACCOUNT_RESTRICTION_REFRESH_SECONDS")
    account_restriction_max_staleness_seconds: float = Field(
        default=60.0, alias="ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS"
    )

    # --- CORS ---
    # GAP-8 (Review Collector final integration): the code-level fallback
    # used to be `["*"]`. Combined with `app_factory.py`'s
    # `allow_credentials=True`, Starlette's CORSMiddleware reflects back
    # ANY requesting Origin with `Access-Control-Allow-Credentials: true`
    # once `allow_origins` contains `"*"` (confirmed against the installed
    # `starlette.middleware.cors.CORSMiddleware.send()`) — effectively
    # trusting every origin with credentials. Every service in this repo
    # already sets `CORS_ORIGINS` explicitly in its own `.env`/`.env.example`,
    # so this fallback is never actually reached today; it is hardened here
    # as defense-in-depth for the root cause, not a behavior change for any
    # currently-configured service. A service that genuinely wants wildcard
    # CORS (rare, and never appropriate with credentials) must now say so
    # explicitly via its own `CORS_ORIGINS=["*"]` rather than getting it by
    # omission.
    cors_origins: list[str] = Field(default_factory=list, alias="CORS_ORIGINS")

    # --- Logging ---
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # --- Rate limiting ---
    rate_limit_per_minute: int = Field(default=60, alias="RATE_LIMIT_PER_MINUTE")

    # --- Feature flags ---
    # Toggles for cross-cutting behavior that isn't fully built out yet
    # (tracing/metrics) or that ops may want to disable per-environment
    # without a redeploy of application logic.
    enable_analytics: bool = Field(default=False, alias="ENABLE_ANALYTICS")
    enable_redis_cache: bool = Field(default=True, alias="ENABLE_REDIS_CACHE")
    enable_rate_limit: bool = Field(default=True, alias="ENABLE_RATE_LIMIT")
    enable_metrics: bool = Field(default=False, alias="ENABLE_METRICS")
    enable_tracing: bool = Field(default=False, alias="ENABLE_TRACING")


@lru_cache
def get_base_settings() -> BaseServiceSettings:
    """Return a cached instance of the base settings.

    Services should expose their own `get_settings()` in `app/core/config.py`
    that returns their extended settings subclass instead of calling this
    directly.
    """
    return BaseServiceSettings()
