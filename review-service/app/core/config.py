"""review-service configuration.

Extends the shared `BaseServiceSettings` with the Review Collector's own
knobs. Every value is sourced from environment variables / `.env` — never
hardcode secrets.

RC-1 scope: campaign + public review session + rating. No AI provider is
wired (see `app/services/ai/`), no Google API, no questionnaire engine.
"""

from functools import lru_cache

from pydantic import Field
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="review-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="review", alias="POSTGRES_SCHEMA")

    # The customer-facing origin the QR short link points at. The QR encodes
    # `${public_base_url}/r/{public_token}`; Nginx's `sendlo.one` vhost
    # proxies `/api/v1/r/*` to this service.
    public_base_url: str = Field(default="https://sendlo.one", alias="REVIEW_PUBLIC_BASE_URL")

    # Review session lifetime. A session older than this is rejected (410)
    # by the rating endpoint; a sweeper deletes stale rows in RC-7.
    session_ttl_hours: int = Field(default=24, alias="REVIEW_SESSION_TTL_HOURS")

    # Salt for hashing a customer IP before storage — a raw IP is never
    # stored, only `sha256(f"{salt}:{ip}")`.
    ip_hash_salt: str = Field(
        default="dev-only-review-ip-salt-change-me", alias="REVIEW_IP_HASH_SALT"
    )

    # Public endpoint IP rate limits (fixed-window counter, per client IP,
    # `sendlo_shared.redis.build_rate_limit_dependency`).
    public_landing_rate_limit_per_minute: int = Field(
        default=120, alias="REVIEW_PUBLIC_LANDING_RATE_LIMIT"
    )
    session_create_rate_limit_per_minute: int = Field(
        default=30, alias="REVIEW_SESSION_CREATE_RATE_LIMIT"
    )
    rating_rate_limit_per_minute: int = Field(default=60, alias="REVIEW_RATING_RATE_LIMIT")
    # RC-2: the questionnaire flow (services / select / questionnaire /
    # answers / complete) shares one per-IP fixed-window limiter.
    questionnaire_rate_limit_per_minute: int = Field(
        default=120, alias="REVIEW_QUESTIONNAIRE_RATE_LIMIT"
    )

    # RC-2 questionnaire bounds.
    max_services_per_session: int = Field(default=20, alias="REVIEW_MAX_SERVICES_PER_SESSION")
    answer_text_max_length: int = Field(default=4000, alias="REVIEW_ANSWER_TEXT_MAX_LENGTH")

    # RC-3 completion bounds (private feedback + review collection). The
    # customer's text is `.strip()`ed and length-checked against these —
    # never rewritten. Its own per-IP fixed-window limiter (`review-completion`
    # scope).
    private_feedback_text_max_length: int = Field(
        default=4000, alias="REVIEW_PRIVATE_FEEDBACK_MAX_LENGTH"
    )
    review_words_max_length: int = Field(default=5000, alias="REVIEW_WORDS_MAX_LENGTH")
    completion_rate_limit_per_minute: int = Field(
        default=60, alias="REVIEW_COMPLETION_RATE_LIMIT"
    )

    # --- RC-2 AI questionnaire generation (config-time only; never invoked
    # in the public customer flow) ---
    # `template` = the deterministic structural generator that ships now.
    # A real LLM provider (SDK + credentials + approval) is still pending;
    # `none` disables generation entirely.
    questionnaire_ai_provider: str = Field(
        default="template", alias="REVIEW_QUESTIONNAIRE_AI_PROVIDER"
    )
    questionnaire_ai_max_questions: int = Field(
        default=12, alias="REVIEW_QUESTIONNAIRE_AI_MAX_QUESTIONS"
    )
    questionnaire_ai_timeout_seconds: float = Field(
        default=30.0, alias="REVIEW_QUESTIONNAIRE_AI_TIMEOUT_SECONDS"
    )
    questionnaire_ai_context_max_chars: int = Field(
        default=8000, alias="REVIEW_QUESTIONNAIRE_AI_CONTEXT_MAX_CHARS"
    )

    # Transactional outbox worker (`app/workers/review_event_publisher.py`).
    outbox_batch_size: int = Field(default=100, alias="REVIEW_OUTBOX_BATCH_SIZE")
    outbox_poll_interval_seconds: float = Field(
        default=2.0, alias="REVIEW_OUTBOX_POLL_INTERVAL_SECONDS"
    )
    outbox_max_publish_attempts: int = Field(
        default=10, alias="REVIEW_OUTBOX_MAX_PUBLISH_ATTEMPTS"
    )

    # --- AI review generation (RC-4) — placeholders only; nothing in RC-1
    # reads these. RC-4 wires a concrete provider under
    # `app/services/ai/providers/` behind `app/services/ai/factory.py`. ---
    ai_provider: str = Field(default="none", alias="REVIEW_AI_PROVIDER")
    ai_model: str = Field(default="", alias="REVIEW_AI_MODEL")
    ai_api_key: str = Field(default="", alias="REVIEW_AI_API_KEY")


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for review-service."""
    return Settings()
