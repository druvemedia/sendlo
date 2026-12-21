"""review-service configuration.

Extends the shared `BaseServiceSettings` with the Review Collector's own
knobs. Every value is sourced from environment variables / `.env` — never
hardcode secrets.

RC-1 scope: campaign + public review session + rating. No AI provider is
wired (see `app/services/ai/`), no Google API, no questionnaire engine.
"""

from functools import lru_cache

from pydantic import Field, field_validator
from sendlo_shared.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    service_name: str = Field(default="review-service", alias="SERVICE_NAME")
    postgres_schema: str = Field(default="review", alias="POSTGRES_SCHEMA")

    # The customer-facing origin the QR short link points at. The QR encodes
    # `${public_base_url}/r/{public_token}`; Nginx's `sendlo.one` vhost
    # proxies `/api/v1/r/*` to this service.
    public_base_url: str = Field(default="https://sendlo.one", alias="REVIEW_PUBLIC_BASE_URL")

    # Task 16: asked whether a Google location belongs to the caller before a link to it is saved. Deployment
    # configuration only, never public; authenticated with ADMIN_SERVICE_CREDENTIAL.
    gmb_service_url: str = Field(default="http://gmb-service:8000", alias="GMB_SERVICE_URL")
    gmb_service_timeout_seconds: float = Field(default=5.0, gt=0, le=30, alias="GMB_SERVICE_TIMEOUT_SECONDS")

    @field_validator("gmb_service_url")
    @classmethod
    def _validate_gmb_service_url(cls, value: str) -> str:
        """Catches a misconfiguration at startup, as gmb-service does for REVIEW_SERVICE_URL."""
        value = value.strip()
        if not value.startswith(("http://", "https://")) or not value.split("://", 1)[1]:
            raise ValueError("GMB_SERVICE_URL must start with http:// or https:// and include a host")
        return value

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
    # GAP-6: GET /{public_token}/session is a read-only, refresh-safe poll —
    # as frequent and as cheap as the landing page load it replaces on
    # resume, so it gets the same generous default as
    # `public_landing_rate_limit_per_minute` rather than sharing that scope
    # (each public route keeps its own counter, same convention as every
    # other limit here).
    session_read_rate_limit_per_minute: int = Field(
        default=120, alias="REVIEW_SESSION_READ_RATE_LIMIT"
    )
    # RC-2: the questionnaire flow (services / select / questionnaire /
    # answers / complete) shares one per-IP fixed-window limiter.
    questionnaire_rate_limit_per_minute: int = Field(
        default=120, alias="REVIEW_QUESTIONNAIRE_RATE_LIMIT"
    )

    # RC-2 questionnaire bounds.
    max_services_per_session: int = Field(default=20, alias="REVIEW_MAX_SERVICES_PER_SESSION")
    answer_text_max_length: int = Field(default=4000, alias="REVIEW_ANSWER_TEXT_MAX_LENGTH")

    # GAP-7: `campaigns.settings` (JSONB) is genuinely opaque — no stable
    # semantic schema exists or is invented here (see
    # docs/BACKEND_REVIEW_COLLECTOR_GAP6_GAP7_CHECKPOINT.md). This is the
    # one safety bound that applies regardless of content: a serialized-size
    # cap on the owner-console request, matching the magnitude of this
    # codebase's other "large free-form text" ceilings (e.g.
    # `additional_instructions`, 8000 chars) rather than inventing a new
    # order of magnitude. Existing rows already in the database are never
    # re-validated — this only bounds new writes.
    campaign_settings_max_bytes: int = Field(
        default=8000, alias="REVIEW_CAMPAIGN_SETTINGS_MAX_BYTES"
    )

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

    # --- RC-4 AI review generation (GOOGLE / 4-5 star route, customer
    # runtime, explicitly customer-triggered). Provider is `ai_provider`
    # above (`none` default / `template` / real pending). ---
    # Legacy single-call knob. AI-1 replaced it with the provider/chain
    # budgets below; PH-1-C moved the generation Redis-lock TTL onto
    # `review_ai_chain_timeout_seconds + review_ai_lock_ttl_margin_seconds`.
    # Nothing operative reads this field any more; kept only so existing
    # `.env` files don't error.
    review_ai_timeout_seconds: float = Field(default=30.0, alias="REVIEW_AI_TIMEOUT_SECONDS")
    # AI-1: real-provider generation runs a fallback chain. Each provider
    # gets `min(provider_timeout, remaining_chain_budget)`; the whole chain
    # (all providers, sequentially) is hard-capped at `chain_timeout`.
    review_ai_provider_timeout_seconds: float = Field(
        default=15.0, alias="REVIEW_AI_PROVIDER_TIMEOUT_SECONDS"
    )
    review_ai_chain_timeout_seconds: float = Field(
        default=45.0, alias="REVIEW_AI_CHAIN_TIMEOUT_SECONDS"
    )
    # PH-1-C: the per-session generation Redis lock must comfortably outlive
    # the whole protected operation — the chain deadline PLUS the outer
    # `wait_for` slack PLUS the surrounding DB build/commit work. The lock
    # TTL is `review_ai_chain_timeout_seconds + review_ai_lock_ttl_margin_seconds`
    # (default 45 + 40 = 85s). The DB uniqueness constraints remain the
    # correctness backstop; this margin only prevents a second request from
    # wastefully re-entering the provider chain while the first is still
    # finishing.
    review_ai_lock_ttl_margin_seconds: int = Field(
        default=40, alias="REVIEW_AI_LOCK_TTL_MARGIN_SECONDS"
    )
    review_ai_max_output_tokens: int = Field(
        default=600, alias="REVIEW_AI_MAX_OUTPUT_TOKENS"
    )
    review_ai_output_max_chars: int = Field(default=1200, alias="REVIEW_AI_OUTPUT_MAX_CHARS")
    review_ai_context_max_chars: int = Field(default=8000, alias="REVIEW_AI_CONTEXT_MAX_CHARS")
    review_ai_field_max_chars: int = Field(default=2000, alias="REVIEW_AI_FIELD_MAX_CHARS")
    # Minimum lexical overlap between generated text and supplied input.
    # A PLAUSIBILITY / anti-garbage backstop only — NOT factuality
    # verification; a legitimate heavy paraphrase may fail here and is
    # simply retryable.
    review_ai_min_input_overlap_ratio: float = Field(
        default=0.35, alias="REVIEW_AI_MIN_INPUT_OVERLAP_RATIO"
    )
    # Per-session caps. Successful generations are capped low; the broader
    # attempt ceiling (successes + every failure) absorbs a flaky provider
    # without permanently consuming the success allowance.
    review_ai_max_generations_per_session: int = Field(
        default=3, alias="REVIEW_AI_MAX_GENERATIONS_PER_SESSION"
    )
    review_ai_max_attempts_per_session: int = Field(
        default=10, alias="REVIEW_AI_MAX_ATTEMPTS_PER_SESSION"
    )
    review_generation_rate_limit_per_minute: int = Field(
        default=10, alias="REVIEW_GENERATION_RATE_LIMIT"
    )
    review_generation_session_rate_limit: int = Field(
        default=3, alias="REVIEW_GENERATION_SESSION_RATE_LIMIT"
    )
    review_generation_session_rate_window_seconds: int = Field(
        default=300, alias="REVIEW_GENERATION_SESSION_RATE_WINDOW_SECONDS"
    )
    review_edit_max_length: int = Field(default=1500, alias="REVIEW_EDIT_MAX_LENGTH")

    # --- RC-5 copy + Google redirect (customer runtime). Sendlo never
    # submits to Google — it returns the finished text + the configured
    # Google review URL and records the handoff. Its own per-IP limiter. ---
    review_handoff_rate_limit_per_minute: int = Field(
        default=30, alias="REVIEW_HANDOFF_RATE_LIMIT"
    )

    # --- RC-6 owner analytics (read-only, creator JWT, live queries over
    # this service's own operational tables). Caps the width of a requested
    # date range so a group-by scan stays bounded. ---
    review_analytics_max_range_days: int = Field(
        default=366, alias="REVIEW_ANALYTICS_MAX_RANGE_DAYS"
    )

    # --- GAP-3 owner reviews / private-feedback inbox (read-only, creator
    # JWT). Same page/page_size + bounded-max convention as admin-service's
    # `list_page` endpoints (`DEFAULT_PAGE_SIZE`/`MAX_PAGE_SIZE`). ---
    review_inbox_default_page_size: int = Field(
        default=25, alias="REVIEW_INBOX_DEFAULT_PAGE_SIZE"
    )
    review_inbox_max_page_size: int = Field(
        default=100, alias="REVIEW_INBOX_MAX_PAGE_SIZE"
    )

    # --- RC-7 retention (`review-retention-worker`): redacts customer
    # free-text + weak session identifiers from aged sessions, prunes
    # long-PUBLISHED `review_outbox` rows, and (PH-1-E) prunes aged
    # `questionnaire_generation_attempts` diagnostic rows. Postgres-only
    # maintenance — no session row is ever deleted. These are ENGINEERING
    # DEFAULTS, not a stated legal/product retention policy; set per policy. ---
    retention_redact_after_days: int = Field(
        default=90, alias="REVIEW_RETENTION_REDACT_AFTER_DAYS"
    )
    retention_outbox_published_after_days: int = Field(
        default=14, alias="REVIEW_RETENTION_OUTBOX_PUBLISHED_AFTER_DAYS"
    )
    # PH-1-E: `questionnaire_generation_attempts` is an append-only,
    # owner/admin-triggered AI-generation diagnostic log (provider / model /
    # error_kind / input_hash / actor ids / token counts — NO customer PII,
    # no prompts, no raw output). Bounded operational retention: rows older
    # than this are deleted in batches by the retention worker.
    retention_generation_attempts_after_days: int = Field(
        default=90, alias="REVIEW_RETENTION_GENERATION_ATTEMPTS_AFTER_DAYS"
    )
    retention_batch_size: int = Field(default=500, alias="REVIEW_RETENTION_BATCH_SIZE")
    retention_max_batches_per_tick: int = Field(
        default=50, alias="REVIEW_RETENTION_MAX_BATCHES_PER_TICK"
    )
    retention_poll_interval_seconds: float = Field(
        default=3600.0, alias="REVIEW_RETENTION_POLL_INTERVAL_SECONDS"
    )

    # Ops/policy assertion only — the app cannot enforce provider-side
    # retention. A future real-provider adapter may check this.
    review_ai_provider_zero_retention: bool = Field(
        default=False, alias="REVIEW_AI_PROVIDER_ZERO_RETENTION"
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
    # AI-1: same per-provider / whole-chain semantics as review generation,
    # its own knobs since questionnaire generation is not latency-critical.
    questionnaire_ai_provider_timeout_seconds: float = Field(
        default=15.0, alias="REVIEW_QUESTIONNAIRE_AI_PROVIDER_TIMEOUT_SECONDS"
    )
    questionnaire_ai_chain_timeout_seconds: float = Field(
        default=45.0, alias="REVIEW_QUESTIONNAIRE_AI_CHAIN_TIMEOUT_SECONDS"
    )
    questionnaire_ai_max_output_tokens: int = Field(
        default=3000, alias="REVIEW_QUESTIONNAIRE_AI_MAX_OUTPUT_TOKENS"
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

    # --- RC-9: outbox publishing visibility, folded into `GET /health` as
    # one boolean (`outbox_publishing`) — not a new endpoint. Both are
    # thresholds, not zero-tolerance flags: a handful of FAILED rows or a
    # row still inside a normal backoff cycle must NOT flip health.
    # `outbox_publishing = failed_count < FAILED_ALERT_THRESHOLD AND
    # (oldest_pending_age_seconds is None OR < STALE_PENDING_SECONDS)`.
    # Capped exponential backoff tops out at 1h between attempts with
    # `outbox_max_publish_attempts` (10) attempts, so a single row can
    # legitimately stay PENDING for a few hours under a real RabbitMQ
    # outage before succeeding or exhausting retries — the staleness
    # default is set well beyond that worst case. ---
    outbox_failed_alert_threshold: int = Field(
        default=5, alias="REVIEW_OUTBOX_FAILED_ALERT_THRESHOLD"
    )
    outbox_stale_pending_seconds: int = Field(
        default=21600, alias="REVIEW_OUTBOX_STALE_PENDING_SECONDS"
    )

    # --- AI provider dispatch ---
    # `ai_provider` / `questionnaire_ai_provider` still select the built-in
    # `template` (deterministic stub) or `none` behaviour. Any OTHER value,
    # OR — authoritatively — the presence of enabled rows in
    # `review.ai_provider_configs` with a matching env key, engages the
    # real-provider `ProviderRouter` (AI-1). `ai_model` / `ai_api_key` are
    # legacy single-provider placeholders, unused by AI-1.
    ai_provider: str = Field(default="none", alias="REVIEW_AI_PROVIDER")
    ai_model: str = Field(default="", alias="REVIEW_AI_MODEL")
    ai_api_key: str = Field(default="", alias="REVIEW_AI_API_KEY")

    # --- AI-1: real provider API keys. ENVIRONMENT SECRETS ONLY — never
    # written to Postgres, logs, events, API responses, or exception text. ---
    review_openai_api_key: str = Field(default="", alias="REVIEW_OPENAI_API_KEY")
    review_gemini_api_key: str = Field(default="", alias="REVIEW_GEMINI_API_KEY")
    review_xai_api_key: str = Field(default="", alias="REVIEW_XAI_API_KEY")

    # --- Business branding images (logo + welcome/banner). review-service is
    # the second real MinIO consumer (auth-service's avatar bucket is the
    # first) — same shared MinIO instance, a separate bucket so the two
    # features' lifecycles/policies never entangle. Architecture mirrors
    # auth-service's avatar pipeline exactly: server-mediated upload,
    # decode/verify/re-encode to WEBP, immutable UUID object keys, public-read
    # bucket policy scoped to this bucket only, served through Nginx's own
    # `/business-images/` proxy — never a raw MinIO URL, never presigned. ---
    minio_endpoint: str = Field(default="minio:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(default="sendlo", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="change-me-minio-secret", alias="MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_business_images_bucket: str = Field(
        default="business-images", alias="MINIO_BUSINESS_IMAGES_BUCKET"
    )
    # PRODUCTION: set to the customer collector's own origin (same value as
    # `public_base_url` above, e.g. "https://sendlo.one/business-images") —
    # NOT a separate domain. The collector's CSP only allows `img-src
    # 'self'` (plus its own dev-only override), so these URLs must be
    # same-origin with the collector app it's rendered in, unlike avatars
    # (consumed only by the owner console, a different app/origin).
    business_image_public_base_url: str = Field(
        default="http://localhost/business-images", alias="BUSINESS_IMAGE_PUBLIC_BASE_URL"
    )
    business_image_max_bytes: int = Field(
        default=8 * 1024 * 1024, alias="BUSINESS_IMAGE_MAX_BYTES"
    )
    # A welcome/banner image is a full-width hero, displayed much larger
    # than a small avatar — auth-service's 1024px avatar cap would look soft
    # here, so this gets its own, wider cap (shrink-only, never upscaled).
    business_welcome_image_max_dimension: int = Field(
        default=1920, alias="BUSINESS_WELCOME_IMAGE_MAX_DIMENSION"
    )
    # The logo sits over the banner at a small, fixed display size — reuse
    # the avatar-proven 1024px-class cap rather than inventing a new one.
    business_logo_max_dimension: int = Field(
        default=1024, alias="BUSINESS_LOGO_MAX_DIMENSION"
    )
    business_image_rate_limit_per_hour: int = Field(
        default=20, alias="BUSINESS_IMAGE_RATE_LIMIT_PER_HOUR"
    )


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for review-service."""
    return Settings()
