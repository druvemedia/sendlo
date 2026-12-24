"""whatsapp-service configuration.

Extends the shared `BaseServiceSettings` with WhatsApp Cloud API credentials.
All values are sourced from environment variables / `.env` — never hardcode
secrets.

Phase 1A scope only: manual connection (System User access token pasted in
directly, per Meta Business Manager) — no Embedded Signup, no OAuth
redirect. See docs/architecture/06-channel-architecture.md's placement note
and the explicit Phase 1A approval: Embedded Signup is deferred, not
forgotten.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from sendlo_shared.config import BaseServiceSettings
from sendlo_shared.enums import Environment

# Known development/placeholder values that must never reach a production
# deployment (WA-0 baseline hardening — see `Settings._reject_production_placeholder_secrets`
# below). Kept next to the class rather than inline in the validator so
# each one stays next to a comment explaining exactly where it comes from.
_DEV_TOKEN_ENCRYPTION_KEY = "zG7fngzMLBI65kNF5tXLVNHZtJBABdzeoGJc_SiLax0="
_DEV_JWT_SECRET_KEY = "change-me-in-production"
# Two distinct placeholder strings can end up here: shared-lib's own
# code-level default for `admin_service_credential` (same string as
# `_DEV_JWT_SECRET_KEY`, coincidentally — see `BaseServiceSettings`), and
# this service's own `.env.example` value. (A pre-existing, documented
# repo-wide inconsistency — see docs/ci-and-quality-gates.md — means other
# services' `.env.example` files use yet other placeholder strings; this
# guard only covers the two that can actually reach whatsapp-service.)
_DEV_ADMIN_SERVICE_CREDENTIALS = {
    "change-me-in-production",
    "admin-service-dev-credential-change-me-2026",
}


class Settings(BaseServiceSettings):
    # A failed start-up must not print the rejected values (Pydantic echoes its input by default).
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    service_name: str = Field(default="whatsapp-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="whatsapp", alias="POSTGRES_SCHEMA")

    # --- WhatsApp Cloud API (Meta Graph API) ---
    # The Cloud API is Meta's Graph API under the WhatsApp product — same
    # host/versioning scheme as instagram-service's Graph API calls, just a
    # different set of edges (`/{phone_number_id}`, `/{phone_number_id}/messages`).
    # The only place that names the version. instagram-service has its own
    # setting. Changing or rolling back: docs/operations/runbook.md §5.11.
    whatsapp_graph_api_base_url: str = Field(
        default="https://graph.facebook.com/v25.0", alias="WHATSAPP_GRAPH_API_BASE_URL"
    )

    # Sendlo's own Meta app (WA-3). With both set, connecting a number checks that the token belongs to this app and
    # subscribes the app to the customer's WABA, and connected accounts are checked regularly. With both empty none of
    # that happens and connecting works as before.
    meta_app_id: str = Field(default="", alias="META_APP_ID")
    meta_app_secret: str = Field(default="", alias="META_APP_SECRET")
    whatsapp_account_check_interval_seconds: int = Field(
        default=6 * 60 * 60, ge=60, alias="WHATSAPP_ACCOUNT_CHECK_INTERVAL_SECONDS"
    )

    # Fernet key encrypting `whatsapp_accounts.access_token` at rest. The
    # default below is a valid but PUBLIC dev-only key — generate a real one
    # per environment with:
    #   python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"
    token_encryption_key: str = Field(
        default=_DEV_TOKEN_ENCRYPTION_KEY,
        alias="TOKEN_ENCRYPTION_KEY",
    )

    # --- Inbound message consumer (Phase 1B) ---
    # Durable queue name `whatsapp_inbound_consumer.py` binds to
    # `whatsapp_message.received` on, declared at startup (bound to the
    # shared events exchange) so no event published before the worker
    # starts is ever lost.
    whatsapp_inbound_queue: str = Field(
        default="whatsapp_inbound_events", alias="WHATSAPP_INBOUND_QUEUE"
    )
    # Waits (JSON list, seconds) between attempts when an inbound message fails because the database or Redis is
    # unavailable. One attempt more than there are entries, then the dead-letter queue: the default covers an
    # outage of about 1 h 40 min. Changing a value creates a new `<queue>.retry.<ms>` queue; the old one drains.
    whatsapp_inbound_retry_delays_seconds: tuple[float, ...] = Field(
        default=(5, 30, 120, 600, 1800, 3600), alias="WHATSAPP_INBOUND_RETRY_DELAYS_SECONDS"
    )

    # How often the inbound consumer repairs missing or wrong phone-number routing entries in Redis from the
    # database (`app/services/account_cache.py`). Must stay well below webhook-service's retry window (~2 hours).
    whatsapp_account_cache_reconcile_interval_seconds: float = Field(
        default=60.0, gt=0, alias="WHATSAPP_ACCOUNT_CACHE_RECONCILE_INTERVAL_SECONDS"
    )

    # --- Send limits (WA-2, `app/services/send_limits.py`) ---
    # Abuse ceilings for new replies; 0 turns a limit off.
    whatsapp_send_limit_per_conversation_per_minute: int = Field(
        default=20, ge=0, alias="WHATSAPP_SEND_LIMIT_PER_CONVERSATION_PER_MINUTE"
    )
    whatsapp_send_limit_per_user_per_minute: int = Field(
        default=60, ge=0, alias="WHATSAPP_SEND_LIMIT_PER_USER_PER_MINUTE"
    )
    whatsapp_send_limit_per_number_per_day: int = Field(
        default=5000, ge=0, alias="WHATSAPP_SEND_LIMIT_PER_NUMBER_PER_DAY"
    )

    # --- Outbound send worker (H3-3) ---
    # Same names/defaults as webhook-service's OUTBOX_POLL_INTERVAL_SECONDS/
    # OUTBOX_BATCH_SIZE and instagram-service's DELIVERY_POLL_INTERVAL_SECONDS/
    # DELIVERY_BATCH_SIZE — this worker follows the identical poll/claim/
    # process shape as both.
    whatsapp_outbound_poll_interval_seconds: float = Field(
        default=2.0, alias="WHATSAPP_OUTBOUND_POLL_INTERVAL_SECONDS"
    )
    whatsapp_outbound_batch_size: int = Field(default=50, alias="WHATSAPP_OUTBOUND_BATCH_SIZE")
    # H3-6-B — the bound on `WhatsAppOutboundSend.attempt_count` a retryable
    # `FAILED` row (`NOT_SENT`/`CONFIRMED_REJECTED_RETRYABLE` only) may be
    # automatically requeued under: `attempt_count < whatsapp_outbound_max_attempts`.
    # Same name/shape as webhook-service's `outbox_max_publish_attempts` —
    # see `WhatsAppOutboundSendRepository.requeue_failed`/`list_retry_due`
    # and `app/workers/whatsapp_outbound_worker.py`'s retry sweep.
    whatsapp_outbound_max_attempts: int = Field(default=3, alias="WHATSAPP_OUTBOUND_MAX_ATTEMPTS")
    # H3-6-C — how long a `SENDING` claim may sit unresolved (measured from
    # `claimed_at`) before the worker's stale-recovery sweep treats it as
    # abandoned (crashed process, hung Meta call that never returned) and
    # transitions it to `UNKNOWN` — NEVER back to `QUEUED`, since
    # `claimed_at` alone can't prove Meta was never reached. Same
    # `claimed_at`-based staleness marker gmb-service's
    # `GmbPostScheduleRepository.list_stale_publishing`/`takeover_stale`
    # use for the identical "abandoned claim" problem — no new column
    # needed. See `WhatsAppOutboundSendRepository.list_stale_sending`/
    # `recover_stale_sending` and the worker's stale-recovery sweep.
    whatsapp_outbound_sending_stale_timeout_seconds: int = Field(
        default=900, alias="WHATSAPP_OUTBOUND_SENDING_STALE_TIMEOUT_SECONDS"
    )
    # H3-7-B — bound on how many times the worker retries the DATABASE
    # write that persists an already-decided outcome (`mark_sent`/
    # `mark_failed`/`mark_unknown`) after a transient DB/session exception
    # (connection loss, pool exhaustion) — NOT a Meta delivery attempt
    # count, and deliberately a separate setting from
    # `whatsapp_outbound_max_attempts` (which governs Meta attempts and
    # `WhatsAppOutboundSend.attempt_count`; persistence retries never touch
    # that column at all). See `_persist_outcome_with_retry` in
    # `app/workers/whatsapp_outbound_worker.py`.
    whatsapp_outbound_outcome_persist_max_attempts: int = Field(
        default=3, alias="WHATSAPP_OUTBOUND_OUTCOME_PERSIST_MAX_ATTEMPTS"
    )

    @model_validator(mode="after")
    def _meta_app_is_complete(self) -> "Settings":
        if bool(self.meta_app_id) != bool(self.meta_app_secret):
            raise ValueError("Configuration error: META_APP_ID and META_APP_SECRET must be set together.")
        if self.meta_app_id and not (self.meta_app_id.isascii() and self.meta_app_id.isdigit()):
            raise ValueError("Configuration error: META_APP_ID must be the Meta app's numeric id.")
        return self

    @model_validator(mode="after")
    def _reject_production_placeholder_secrets(self) -> "Settings":
        """WA-0 baseline hardening: fail fast at startup rather than silently
        running production on a known dev/placeholder secret.

        Scoped to `ENVIRONMENT=production` only — development/staging/test
        keep using the `.env.example` defaults exactly as today. Error
        messages name which configuration category is invalid without ever
        printing the actual value (this service's own or anyone else's).
        """
        if self.environment != Environment.PRODUCTION:
            return self

        if self.token_encryption_key == _DEV_TOKEN_ENCRYPTION_KEY:
            raise ValueError(
                "Production configuration error: TOKEN_ENCRYPTION_KEY must not use "
                "the development/default value in production."
            )
        if self.jwt_secret_key == _DEV_JWT_SECRET_KEY:
            raise ValueError(
                "Production configuration error: JWT_SECRET_KEY must not use the "
                "development/default value in production."
            )
        if self.admin_service_credential in _DEV_ADMIN_SERVICE_CREDENTIALS:
            raise ValueError(
                "Production configuration error: ADMIN_SERVICE_CREDENTIAL must not "
                "use a known placeholder value in production."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for whatsapp-service."""
    return Settings()
