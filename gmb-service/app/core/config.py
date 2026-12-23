"""gmb-service configuration.

Extends the shared `BaseServiceSettings` with Google Business Profile OAuth
and API credentials. All values are sourced from environment variables /
`.env` — never hardcode secrets.
"""

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from sendlo_shared.config import BaseServiceSettings, reject_example_secrets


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
    # GMB-1: same safety-cap purpose as `location_discovery_max_pages`, for
    # the separate paginated `accounts.list` call — Google's documented
    # `pageSize` default AND maximum for this specific endpoint is 20 (vs.
    # 100 for locations), so this is deliberately its own setting rather
    # than reusing `location_discovery_max_pages`.
    account_discovery_max_pages: int = Field(default=20, alias="GMB_ACCOUNT_DISCOVERY_MAX_PAGES")

    # GMB-2 compliance fix: Google's Business Profile API Content policy
    # requires stored Content be "temporary for no more than 30 calendar
    # days" — see `GmbLocation`'s model docstring's "Google Business
    # Profile API Content retention" section for the full policy
    # analysis and exactly which columns this governs (both profile
    # fields AND `google_account_resource`/`google_location_resource` —
    # a locked product decision, not inferred). Configurable but must
    # never exceed the policy's own maximum in production; defaults to
    # it, same convention as `gmb_review_content_retention_days`.
    gmb_profile_content_retention_days: int = Field(
        default=30, le=30, alias="GMB_PROFILE_CONTENT_RETENTION_DAYS"
    )
    # How often the standalone retention worker wakes to sweep expired
    # profile Content — see `app/workers/profile_retention_worker.py`.
    # Mirrors `review-service`'s `retention_poll_interval_seconds` shape:
    # cheap indexed check, so a short interval is fine.
    gmb_profile_retention_poll_interval_seconds: float = Field(
        default=3600.0, alias="GMB_PROFILE_RETENTION_POLL_INTERVAL_SECONDS"
    )
    # Bounded batch size per sweep call, same purpose as every other
    # worker's batch cap in this file — never sweep unbounded rows in one
    # transaction.
    gmb_profile_retention_batch_size: int = Field(
        default=500, alias="GMB_PROFILE_RETENTION_BATCH_SIZE"
    )

    # --- GMB-CONNECTION-1: automatic profile refresh ---
    # Before this, `locations.get` ran only at enable-time, so an enabled
    # location nobody reopened reached its Content expiry and lost its
    # Google identifiers (review sync, posting and series all stop). The
    # review-sync worker now re-runs the UNCHANGED `_sync_profile` for an
    # enabled location whose last successful profile fetch is older than
    # `gmb_profile_refresh_interval_days` — see `review_sync_worker.py`.
    # The interval is capped well below the 30-day retention window so a
    # run of failures still leaves weeks of retries before expiry.
    gmb_profile_refresh_enabled: bool = Field(default=True, alias="GMB_PROFILE_REFRESH_ENABLED")
    gmb_profile_refresh_interval_days: int = Field(
        default=7, ge=1, le=20, alias="GMB_PROFILE_REFRESH_INTERVAL_DAYS"
    )
    # One Redis claim per location (`SET NX EX`): dedupes concurrent
    # workers AND throttles a persistently failing refresh, which records no
    # timestamp of its own, to one Google attempt per window instead of one
    # per review-sync pass (~30 min).
    gmb_profile_refresh_failure_backoff_seconds: int = Field(
        default=21600, ge=60, alias="GMB_PROFILE_REFRESH_FAILURE_BACKOFF_SECONDS"
    )
    # Never refresh a location this close to its Content expiry: a refresh
    # in flight while the retention sweep clears the row would save fresh
    # profile fields onto a row whose identifiers were just cleared.
    gmb_profile_refresh_min_remaining_seconds: int = Field(
        default=3600, ge=0, alias="GMB_PROFILE_REFRESH_MIN_REMAINING_SECONDS"
    )

    # --- Review sync (Phase 2) ---
    # Reviews remain on the LEGACY My Business API v4 — Google never
    # migrated review listing/reply to a dedicated API when it split the
    # rest of the old My Business API into the newer per-purpose APIs
    # above (see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md, "Google API
    # Findings"). Gated separately from account/location discovery behind
    # Google's Business Profile API Access Request Form approval — see
    # that same doc; this project's request is pending at 0 QPM as of
    # Phase 2, so every live call against this host is expected to fail
    # until approved. Tests never hit this host — see
    # tests/fake_google_client.py / tests/test_google_client_reviews.py.
    gmb_reviews_base_url: str = Field(
        default="https://mybusiness.googleapis.com/v4", alias="GMB_REVIEWS_BASE_URL"
    )
    # How often the worker WAKES to check which locations are due — not
    # the per-location sync cadence itself (see below). Short, since
    # checking "is anything due" is a cheap indexed query regardless of
    # how many locations exist.
    gmb_review_sync_poll_interval_seconds: float = Field(
        default=60.0, alias="GMB_REVIEW_SYNC_POLL_INTERVAL_SECONDS"
    )
    # How often EACH location is actually re-synced. 30 minutes by
    # default — deliberately conservative given Google's default quota is
    # shared project-wide across every connected business; revisit once
    # this project has an approved, known quota to plan against (see
    # architecture doc's scalability section).
    gmb_review_sync_interval_seconds: float = Field(
        default=1800.0, alias="GMB_REVIEW_SYNC_INTERVAL_SECONDS"
    )
    # Random jitter (0..N seconds) added to a location's next scheduled
    # sync time every time it's recomputed — prevents every enabled
    # location from firing in lockstep, especially right after a worker
    # restart when many locations can look "due" simultaneously.
    gmb_review_sync_jitter_seconds: float = Field(
        default=300.0, alias="GMB_REVIEW_SYNC_JITTER_SECONDS"
    )
    # Max locations synced concurrently in one worker pass, each on its
    # own DB session (AsyncSession is not safe for concurrent use from
    # multiple coroutines) — see review_sync_worker.py.
    gmb_review_sync_concurrency: int = Field(default=5, alias="GMB_REVIEW_SYNC_CONCURRENCY")
    # How many due locations one worker pass considers at all, before the
    # concurrency cap further limits how many run at once.
    gmb_review_sync_batch_size: int = Field(default=50, alias="GMB_REVIEW_SYNC_BATCH_SIZE")
    # Google's documented maximum for accounts.locations.reviews.list.
    gmb_review_sync_page_size: int = Field(default=50, alias="GMB_REVIEW_SYNC_PAGE_SIZE")
    # Safety cap mirroring `location_discovery_max_pages` — prevents a
    # runaway loop if Google ever returned a non-terminating
    # `nextPageToken` sequence for an unusually review-heavy location.
    gmb_review_sync_max_pages: int = Field(default=20, alias="GMB_REVIEW_SYNC_MAX_PAGES")
    # Bounded retry attempts for a single page fetch on 429/5xx/timeout
    # (401/403/404 are never retried this way — see
    # review_sync_service.py). Backoff uses
    # `sendlo_shared.utils.capped_exponential_backoff_seconds` with these
    # bounds, unless Google sends a `Retry-After` header (429 only), which
    # takes precedence.
    gmb_review_sync_max_retries: int = Field(default=4, alias="GMB_REVIEW_SYNC_MAX_RETRIES")
    gmb_review_sync_retry_base_seconds: int = Field(default=5, alias="GMB_REVIEW_SYNC_RETRY_BASE_SECONDS")
    gmb_review_sync_retry_max_seconds: int = Field(default=120, alias="GMB_REVIEW_SYNC_RETRY_MAX_SECONDS")
    # Google Business Profile APIs policy: API-sourced Content may be
    # stored temporarily for no more than 30 calendar days — see
    # `GmbReview`'s model docstring. Configurable but defaults to the
    # policy's own maximum, never a longer value in production.
    gmb_review_content_retention_days: int = Field(default=30, alias="GMB_REVIEW_CONTENT_RETENTION_DAYS")
    # Durable queue name for the future AI worker (Phase 5) to consume
    # `gmb.review.discovered` from — declared (bound to the shared events
    # exchange) by review-sync-worker at startup even though nothing
    # consumes it yet, so no event published between now and Phase 5 is
    # lost. See review_sync_worker.py.
    gmb_review_discovered_queue: str = Field(
        default="gmb_review_discovered_events", alias="GMB_REVIEW_DISCOVERED_QUEUE"
    )

    # --- Unified Notifications Phase 1: `gmb-event-publisher` drains `gmb.gmb_event_outbox` ---
    gmb_event_outbox_batch_size: int = Field(default=100, alias="GMB_EVENT_OUTBOX_BATCH_SIZE")
    gmb_event_outbox_poll_interval_seconds: float = Field(default=2.0, alias="GMB_EVENT_OUTBOX_POLL_INTERVAL_SECONDS")
    # After this many failed publish attempts a row is FAILED and never retried automatically.
    gmb_event_outbox_max_publish_attempts: int = Field(default=10, alias="GMB_EVENT_OUTBOX_MAX_PUBLISH_ATTEMPTS")
    # PUBLISHED rows older than this are deleted by the publisher (identifiers only; nothing reads them).
    gmb_event_outbox_retention_days: int = Field(default=7, alias="GMB_EVENT_OUTBOX_RETENTION_DAYS")
    # Phase 1.1 monitoring (`app/services/gmb_event_outbox_monitor.py`): read-only, never changes delivery.
    # A PENDING row older than this is a backlog. Rows normally publish within seconds; a RabbitMQ blip of a
    # few minutes clears within ~10 minutes of backoff, so 30 minutes means "not draining".
    gmb_event_outbox_stale_pending_seconds: int = Field(
        default=1800, ge=60, alias="GMB_EVENT_OUTBOX_STALE_PENDING_SECONDS"
    )
    # This many rows turned FAILED within the alert window degrade health. FAILED rows are never pruned or
    # retried automatically, so only recent ones alert; the total stays visible on the internal endpoint.
    gmb_event_outbox_failed_alert_threshold: int = Field(
        default=1, ge=1, alias="GMB_EVENT_OUTBOX_FAILED_ALERT_THRESHOLD"
    )
    gmb_event_outbox_failed_alert_window_seconds: int = Field(
        default=86400, ge=60, alias="GMB_EVENT_OUTBOX_FAILED_ALERT_WINDOW_SECONDS"
    )
    # The publisher completes a pass at least every poll interval (2 s idle); no completed pass for this long
    # means it is down or stuck.
    gmb_event_publisher_stale_seconds: int = Field(default=120, ge=10, alias="GMB_EVENT_PUBLISHER_STALE_SECONDS")
    # How often the publisher writes its status to Redis.
    gmb_event_publisher_status_interval_seconds: float = Field(
        default=15.0, gt=0, alias="GMB_EVENT_PUBLISHER_STATUS_INTERVAL_SECONDS"
    )
    # The public `/health` answer is reused for this long, so polling it can't load the database.
    gmb_event_outbox_health_cache_seconds: float = Field(
        default=30.0, ge=0, alias="GMB_EVENT_OUTBOX_HEALTH_CACHE_SECONDS"
    )

    # --- AI-COMMON-3/5: review-reply generation ---
    # Provider-neutral execution (adapters, fallback router, error
    # taxonomy) lives in `sendlo_ai` (see
    # docs/AI_COMMON_ARCHITECTURE_AUDIT.md). `template` is the
    # deterministic non-AI stub used for dev/CI/offline — no SDK, no
    # network call, exactly review-service's own RC-1 bootstrap pattern.
    # `none` disables generation cleanly. Any OTHER value (the production
    # default) means "remote" — resolve the provider/model/priority chain
    # from Review Service's authoritative configuration (AI-COMMON-5's
    # `app/services/ai/remote_provider_config.py`) instead of a local
    # single-provider name. There is no local `gmb_reply_ai_model` setting
    # any more — the model now comes from Review Service's chain, per
    # provider; only the API KEY stays local (see below) — Review Service
    # never sees or returns a credential.
    gmb_reply_ai_provider: str = Field(default="template", alias="GMB_REPLY_AI_PROVIDER")
    gmb_openai_api_key: str = Field(default="", alias="GMB_OPENAI_API_KEY")
    gmb_gemini_api_key: str = Field(default="", alias="GMB_GEMINI_API_KEY")
    gmb_xai_api_key: str = Field(default="", alias="GMB_XAI_API_KEY")

    # Same shape as review-service's REVIEW_AI_PROVIDER_TIMEOUT_SECONDS /
    # REVIEW_AI_CHAIN_TIMEOUT_SECONDS / REVIEW_AI_LOCK_TTL_MARGIN_SECONDS —
    # independently configurable, not shared values, per
    # docs/AI_COMMON_ARCHITECTURE_AUDIT.md §20 (each consumer owns its own
    # deadline; ai-lib only owns the mechanism).
    gmb_reply_ai_provider_timeout_seconds: float = Field(
        default=15.0, alias="GMB_REPLY_AI_PROVIDER_TIMEOUT_SECONDS"
    )
    gmb_reply_ai_chain_timeout_seconds: float = Field(
        default=45.0, alias="GMB_REPLY_AI_CHAIN_TIMEOUT_SECONDS"
    )
    gmb_reply_ai_lock_ttl_margin_seconds: int = Field(
        default=40, alias="GMB_REPLY_AI_LOCK_TTL_MARGIN_SECONDS"
    )
    gmb_reply_ai_max_output_tokens: int = Field(default=400, alias="GMB_REPLY_AI_MAX_OUTPUT_TOKENS")
    # Sendlo's own operational cap — not asserted as Google's exact reply
    # length limit (unverified here; see AI-COMMON-4's own note on not
    # assuming unverified provider/platform limits).
    gmb_reply_ai_output_max_chars: int = Field(default=1500, alias="GMB_REPLY_AI_OUTPUT_MAX_CHARS")
    # Smallest common protection against runaway retries for one review —
    # mirrors review-service's REVIEW_AI_MAX_ATTEMPTS_PER_SESSION in spirit,
    # not value (see docs/AI_COMMON_ARCHITECTURE_AUDIT.md §19).
    gmb_reply_ai_max_attempts_per_review: int = Field(
        default=5, alias="GMB_REPLY_AI_MAX_ATTEMPTS_PER_REVIEW"
    )

    # --- GMB-9F: automatic (unattended) review-reply generation + publish ---
    # Narrowly scoped additions only, following the existing GMB config
    # conventions above (`gmb_review_sync_*`) — never a shared/reused
    # value, per docs/AI_COMMON_ARCHITECTURE_AUDIT.md §20's "each consumer
    # owns its own deadline/cap" rule, applied here to the automation
    # worker's own knobs.
    #
    # How often the worker WAKES to scan for eligible locations/reviews —
    # same "cheap indexed check, short interval is fine" reasoning as
    # `gmb_review_sync_poll_interval_seconds`.
    gmb_reply_automation_poll_interval_seconds: float = Field(
        default=60.0, alias="GMB_REPLY_AUTOMATION_POLL_INTERVAL_SECONDS"
    )
    # How many consented (`reply_mode == AUTO_4_5` + active consent)
    # locations one scan pass considers at all — mirrors
    # `gmb_review_sync_batch_size`'s exact purpose.
    gmb_reply_automation_batch_size: int = Field(default=50, alias="GMB_REPLY_AUTOMATION_BATCH_SIZE")
    # Max review AUTOMATIONS run concurrently in one worker pass, each on
    # its own DB session — mirrors `gmb_review_sync_concurrency`'s exact
    # reasoning (an `AsyncSession` is not safe for concurrent use).
    gmb_reply_automation_concurrency: int = Field(default=5, alias="GMB_REPLY_AUTOMATION_CONCURRENCY")
    # Per-location cap PER SCAN CYCLE — bounds how many reviews at any one
    # location are automated in a single pass, so a location with a large
    # eligible backlog (GMB-9F's explicit backlog-processing requirement)
    # is worked through over several cycles rather than one cycle
    # attempting an unbounded number of Google writes for one location.
    gmb_reply_automation_per_location_max_per_cycle: int = Field(
        default=10, alias="GMB_REPLY_AUTOMATION_PER_LOCATION_MAX_PER_CYCLE"
    )
    # Bounded retries for automation, per review — deliberately SEPARATE
    # from `gmb_reply_ai_max_attempts_per_review` (the OWNER's own manual
    # budget): an automation attempt is `origin=AUTOMATION`, counted only
    # against THIS cap (see
    # `GmbReplyGenerationAttemptRepository.count_for_review_by_origin`),
    # so a run of automation failures can never exhaust the owner's manual
    # attempts, and vice versa.
    gmb_reply_automation_max_attempts_per_review: int = Field(
        default=3, alias="GMB_REPLY_AUTOMATION_MAX_ATTEMPTS_PER_REVIEW"
    )
    # Short pause before the ONE immediate recovery of a `reviews.updateReply`
    # 404 (read the review again, then re-send the SAME approved reply once) —
    # see `GmbReplyGenerationService._recover_reply_write_404`. Held inside the
    # publish lock already taken by the caller, so it also serializes recovery.
    # Deliberately short: a transient write-side Google inconsistency, not a
    # backoff schedule (anything longer falls back to the sync-driven ladder).
    gmb_reply_write_404_recovery_delay_seconds: float = Field(
        default=3.0, alias="GMB_REPLY_WRITE_404_RECOVERY_DELAY_SECONDS", ge=0, le=15
    )

    # --- AI-COMMON-4/5: Google Business Profile post generation ---
    # Same seam shape as AI-COMMON-3/5's review-reply settings above (own
    # `template`/`none`/"remote" provider selection, same shared
    # GMB_*_API_KEY credentials, same remote-chain resolution) — mirrors
    # review-service's own two independent settings for review vs.
    # questionnaire generation, both backed by the SAME DB-owned chain.
    gmb_post_ai_provider: str = Field(default="template", alias="GMB_POST_AI_PROVIDER")
    gmb_post_ai_provider_timeout_seconds: float = Field(
        default=15.0, alias="GMB_POST_AI_PROVIDER_TIMEOUT_SECONDS"
    )
    gmb_post_ai_chain_timeout_seconds: float = Field(
        default=45.0, alias="GMB_POST_AI_CHAIN_TIMEOUT_SECONDS"
    )
    # GMB-10C: raised from 400. The provider budget covers the WHOLE
    # structured JSON response (title + body + cta_text + JSON overhead),
    # not just the body. A 1500-char body is ~375 tokens at ~4 chars/token
    # (English) and up to ~500 at a pessimistic ~3 chars/token (other
    # languages/tokenizers); title (~20) + cta_text (~15) + JSON scaffolding
    # (~40) brings the worst case to ~575. 700 leaves bounded headroom
    # without being open-ended. 1500 chars stays Sendlo's own operational
    # ceiling (enforced by the validator, never by truncation).
    gmb_post_ai_max_output_tokens: int = Field(default=700, alias="GMB_POST_AI_MAX_OUTPUT_TOKENS")
    # Sendlo's own operational cap — not asserted as Google's exact post
    # body length limit (unverified this session; see
    # gmb_post_generation_service.py's module docstring).
    gmb_post_ai_output_max_chars: int = Field(default=1500, alias="GMB_POST_AI_OUTPUT_MAX_CHARS")
    # GMB-12G-1: once the model has judged an owner's exact manual topic unrelated to
    # the business (`rejection_reason = unrelated_topic`), a repeat of that same
    # normalised topic at that location is refused BEFORE any AI call for this many
    # days (measured against the database clock). A reworded topic is always judged
    # again. 0 disables the pre-AI block (the in-call verdict still applies).
    gmb_post_unrelated_topic_block_days: int = Field(default=30, ge=0, alias="GMB_POST_UNRELATED_TOPIC_BLOCK_DAYS")

    # --- GMB-10D: automatic post thumbnail image generation ---
    # `GMB_POST_IMAGE_MODE` is the DEPLOYMENT-level switch and stays local.
    # "off" (default): nothing changes — no image, no provider call, no
    # latency. "template": a deterministic, text-free placeholder visual for
    # dev/CI (never production truth). "remote": real image providers.
    # In "remote" mode the provider chain (enabled/priority) AND the model per
    # provider come from Super Admin's central IMAGE configuration (Review
    # Service `ai_image_provider_configs`, read via
    # `shared_image_provider_config_cache`) — there is deliberately NO local
    # image-model setting (GMB-10D.3 retired GMB_POST_IMAGE_OPENAI_MODEL /
    # GMB_POST_IMAGE_GEMINI_MODEL). Only the API keys are GMB-local
    # (`GMB_OPENAI_API_KEY` / `GMB_GEMINI_API_KEY`, above).
    gmb_post_image_mode: str = Field(default="off", alias="GMB_POST_IMAGE_MODE")
    gmb_post_image_provider_timeout_seconds: float = Field(
        default=60.0, alias="GMB_POST_IMAGE_PROVIDER_TIMEOUT_SECONDS"
    )
    gmb_post_image_chain_timeout_seconds: float = Field(
        default=90.0, alias="GMB_POST_IMAGE_CHAIN_TIMEOUT_SECONDS"
    )
    # Raw provider output ceiling / final stored-file ceiling (bytes).
    gmb_post_image_max_source_bytes: int = Field(default=10_485_760, alias="GMB_POST_IMAGE_MAX_SOURCE_BYTES")
    gmb_post_image_max_bytes: int = Field(default=5_242_880, alias="GMB_POST_IMAGE_MAX_BYTES")
    # Sane dimension window for what a provider may return (pixels per side).
    gmb_post_image_min_dimension: int = Field(default=400, alias="GMB_POST_IMAGE_MIN_DIMENSION")
    gmb_post_image_max_dimension: int = Field(default=4096, alias="GMB_POST_IMAGE_MAX_DIMENSION")
    # Final stored thumbnail: landscape 3:2, this many pixels wide.
    gmb_post_image_target_width: int = Field(default=1200, alias="GMB_POST_IMAGE_TARGET_WIDTH")
    gmb_post_image_jpeg_quality: int = Field(default=88, alias="GMB_POST_IMAGE_JPEG_QUALITY")
    gmb_post_image_logo_max_bytes: int = Field(default=2_097_152, alias="GMB_POST_IMAGE_LOGO_MAX_BYTES")
    # Generated thumbnails are Sendlo-produced (not Google Content); this is
    # the object-storage lifecycle, swept by the existing post retention worker.
    gmb_post_image_retention_days: int = Field(default=90, alias="GMB_POST_IMAGE_RETENTION_DAYS")
    # --- GMB-12C: asynchronous image jobs (interactive `remote` generation) ---
    # The API only queues the image (PENDING, not started); the post-series
    # worker claims queued jobs with a DB compare-and-swap and runs them. A
    # started run still PENDING after `stale_pending_seconds` belongs to a dead
    # worker and is re-run, at most `max_attempts` runs in total, then
    # finalized FAILED (`RECOVERY_EXHAUSTED`). The effective stale threshold is
    # never below the chain timeout + lock margin (`image_stale_pending_seconds`).
    # A PENDING job older than `job_max_age_seconds` is never started again.
    gmb_post_image_stale_pending_seconds: int = Field(default=600, alias="GMB_POST_IMAGE_STALE_PENDING_SECONDS")
    gmb_post_image_max_attempts: int = Field(default=2, ge=1, alias="GMB_POST_IMAGE_MAX_ATTEMPTS")
    gmb_post_image_job_max_age_seconds: int = Field(default=86_400, alias="GMB_POST_IMAGE_JOB_MAX_AGE_SECONDS")
    gmb_post_image_job_batch_size: int = Field(default=10, ge=1, alias="GMB_POST_IMAGE_JOB_BATCH_SIZE")
    gmb_post_image_job_concurrency: int = Field(default=2, ge=1, alias="GMB_POST_IMAGE_JOB_CONCURRENCY")

    # --- GMB-10D: object storage for generated thumbnails (service-local
    # credentials, same shared MinIO instance as review-service/auth-service,
    # its own bucket; public URL served through an Nginx proxy location). ---
    minio_endpoint: str = Field(default="minio:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(default="sendlo", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="change-me-minio-secret", alias="MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")
    minio_gmb_post_images_bucket: str = Field(default="gmb-post-images", alias="MINIO_GMB_POST_IMAGES_BUCKET")
    gmb_post_image_public_base_url: str = Field(
        default="http://localhost/gmb-post-images", alias="GMB_POST_IMAGE_PUBLIC_BASE_URL"
    )

    # --- GMB-10D.2: owner-uploaded, per-location brand logo ---
    # A PRIVATE bucket (no anonymous access, no public URL): the raw logo is
    # only ever read server-side by GMB, to composite onto a thumbnail; only
    # the final composite is public (the bucket above). Same shared MinIO
    # credentials as every other service; its own bucket so the two lifecycles
    # and privacy models never entangle.
    minio_gmb_logos_bucket: str = Field(default="gmb-logos", alias="MINIO_GMB_LOGOS_BUCKET")
    # Raw upload ceiling (bytes) — enforced while streaming the request body.
    gmb_logo_upload_max_bytes: int = Field(default=5 * 1024 * 1024, alias="GMB_LOGO_UPLOAD_MAX_BYTES")
    # Longest side accepted on input (checked from the header, before any
    # pixel decode) and the longest side stored (shrink-only). 512px is ~2x
    # the largest size the compositor ever draws (22% of a 1200px canvas).
    gmb_logo_max_input_dimension: int = Field(default=4096, alias="GMB_LOGO_MAX_INPUT_DIMENSION")
    gmb_logo_max_dimension: int = Field(default=512, alias="GMB_LOGO_MAX_DIMENSION")
    gmb_logo_min_dimension: int = Field(default=16, alias="GMB_LOGO_MIN_DIMENSION")
    gmb_logo_upload_rate_limit_per_hour: int = Field(
        default=20, alias="GMB_LOGO_UPLOAD_RATE_LIMIT_PER_HOUR"
    )

    # Audit PH-05: uploaded photos and logos are decoded in this many threads, so the
    # API keeps answering. It also bounds memory: one waiting or running image per slot.
    gmb_image_processing_concurrency: int = Field(
        default=2, ge=1, le=16, alias="GMB_IMAGE_PROCESSING_CONCURRENCY"
    )

    # --- GMB-PHOTOS-1: owner-uploaded business photos, published to the location's
    # Google media (`accounts.locations.media`, uploaded from BYTES — no public URL).
    # Off by default: uploads are refused and the worker makes no Google call. ---
    gmb_location_photos_enabled: bool = Field(default=False, alias="GMB_LOCATION_PHOTOS_ENABLED")
    # A PRIVATE bucket of its own (never the public thumbnail bucket, never the logo bucket).
    minio_gmb_location_photos_bucket: str = Field(
        default="gmb-location-photos", alias="MINIO_GMB_LOCATION_PHOTOS_BUCKET"
    )
    # Files per upload request. Nginx caps a request body at 20 MB
    # (infra/nginx/nginx.conf), so clients send larger sets as several batches.
    gmb_location_photo_max_files_per_batch: int = Field(
        default=10, ge=1, le=50, alias="GMB_LOCATION_PHOTO_MAX_FILES_PER_BATCH"
    )
    # Raw bytes accepted per file (enforced while streaming). The STORED/uploaded
    # file is a re-encoded JPEG that must satisfy Google's own limits below.
    gmb_location_photo_upload_max_bytes: int = Field(
        default=15 * 1024 * 1024, alias="GMB_LOCATION_PHOTO_UPLOAD_MAX_BYTES"
    )
    # Longest side accepted on input (header check, before any decode) and stored (shrink-only).
    gmb_location_photo_max_input_dimension: int = Field(
        default=10000, alias="GMB_LOCATION_PHOTO_MAX_INPUT_DIMENSION"
    )
    gmb_location_photo_max_dimension: int = Field(default=3072, alias="GMB_LOCATION_PHOTO_MAX_DIMENSION")
    # Google Business Profile photo requirements (JPG/PNG, 10 KB - 5 MB, >= 250 px).
    gmb_location_photo_min_dimension: int = Field(default=250, ge=250, alias="GMB_LOCATION_PHOTO_MIN_DIMENSION")
    gmb_location_photo_min_bytes: int = Field(default=10_240, ge=10_240, alias="GMB_LOCATION_PHOTO_MIN_BYTES")
    gmb_location_photo_max_bytes: int = Field(
        default=5 * 1024 * 1024, le=5 * 1024 * 1024, alias="GMB_LOCATION_PHOTO_MAX_BYTES"
    )
    gmb_location_photo_upload_rate_limit_per_hour: int = Field(
        default=30, alias="GMB_LOCATION_PHOTO_UPLOAD_RATE_LIMIT_PER_HOUR"
    )
    # Byte upload to Google's media upload endpoint (`media:startUpload` -> this).
    gmb_media_upload_base_url: str = Field(
        default="https://mybusiness.googleapis.com/upload/v1/media", alias="GMB_MEDIA_UPLOAD_BASE_URL"
    )
    gmb_media_upload_timeout_seconds: float = Field(default=60.0, alias="GMB_MEDIA_UPLOAD_TIMEOUT_SECONDS")
    # Worker (`app/workers/location_photo_worker.py`).
    gmb_location_photo_poll_interval_seconds: float = Field(
        default=10.0, alias="GMB_LOCATION_PHOTO_POLL_INTERVAL_SECONDS"
    )
    gmb_location_photo_batch_size: int = Field(default=10, ge=1, alias="GMB_LOCATION_PHOTO_BATCH_SIZE")
    gmb_location_photo_concurrency: int = Field(default=2, ge=1, alias="GMB_LOCATION_PHOTO_CONCURRENCY")
    # A claim older than this belongs to a dead worker. Must exceed one full run:
    # token refresh + startUpload + byte upload + create (HTTP timeouts above).
    gmb_location_photo_claim_ttl_seconds: int = Field(
        default=300, ge=120, alias="GMB_LOCATION_PHOTO_CLAIM_TTL_SECONDS"
    )
    # Automatic attempts for TRANSIENT failures before a create was sent (429/5xx/network).
    gmb_location_photo_max_attempts: int = Field(default=3, ge=1, le=10, alias="GMB_LOCATION_PHOTO_MAX_ATTEMPTS")
    gmb_location_photo_retry_base_seconds: int = Field(default=60, ge=1, alias="GMB_LOCATION_PHOTO_RETRY_BASE_SECONDS")
    gmb_location_photo_sync_max_pages: int = Field(default=10, ge=1, le=50, alias="GMB_LOCATION_PHOTO_SYNC_MAX_PAGES")
    # Sendlo's private copy is deleted this long after the photo is on Google (or removed).
    gmb_location_photo_local_retention_days: int = Field(
        default=30, ge=1, alias="GMB_LOCATION_PHOTO_LOCAL_RETENTION_DAYS"
    )

    # --- GMB-11G: owner service catalog (Sendlo-owned, never written to Google) ---
    # Sendlo product limit on owner-entered services per location (all rows,
    # active or not), same convention as GMB_POST_SERIES_ACTIVE_LIMIT_PER_LOCATION.
    gmb_owner_services_max_per_location: int = Field(
        default=100, ge=1, alias="GMB_OWNER_SERVICES_MAX_PER_LOCATION"
    )
    # Per-user cap on owner-service writes (create/update/delete), per minute.
    gmb_owner_services_write_rate_limit_per_minute: int = Field(
        default=30, ge=1, alias="GMB_OWNER_SERVICES_WRITE_RATE_LIMIT_PER_MINUTE"
    )

    # --- GMB-6: Local Posts approval + publishing ---
    # Same TTL-margin shape as `gmb_reply_ai_lock_ttl_margin_seconds` —
    # the `gmb-post-publish:{post_id}` lock's TTL is this location's own
    # AI chain timeout (reused; publishing itself is far faster than a
    # generation call, but there's no separate "post publish timeout" to
    # size against) plus this safety margin.
    gmb_post_publish_lock_ttl_margin_seconds: int = Field(
        default=40, alias="GMB_POST_PUBLISH_LOCK_TTL_MARGIN_SECONDS"
    )
    # Google Business Profile APIs policy (see `GmbLocation`'s module
    # docstring's full analysis): a published LocalPost's OWN resource
    # identifier is Business Profile API Content too — same "no
    # identifier exemption" reasoning already locked for reviews/
    # locations, see `GmbPostGenerationAttempt`'s own docstring. Defaults
    # to, and is capped at, the policy's own maximum.
    gmb_post_content_retention_days: int = Field(
        default=30, le=30, alias="GMB_POST_CONTENT_RETENTION_DAYS"
    )
    # GMB-7: how often the standalone post-content-retention worker wakes
    # to sweep expired `google_post_resource_id`s — same shape/reasoning
    # as `gmb_profile_retention_poll_interval_seconds` (cheap indexed
    # check, short interval is fine). See
    # `app/workers/post_content_retention_worker.py`.
    gmb_post_retention_poll_interval_seconds: float = Field(
        default=3600.0, alias="GMB_POST_RETENTION_POLL_INTERVAL_SECONDS"
    )
    # Bounded batch size per sweep call, same purpose/default as
    # `gmb_profile_retention_batch_size`.
    gmb_post_retention_batch_size: int = Field(
        default=500, alias="GMB_POST_RETENTION_BATCH_SIZE"
    )

    # --- GMB-10F: one-time post scheduling (Sendlo-owned; no Google scheduledTime) ---
    # Owner-facing window: a schedule must be at least `min_lead` and at most
    # `max_window_days` ahead of DATABASE time, and additionally never later
    # than the earlier of (location Google-content expiry - margin) and
    # (expected image expiry - margin). See `GmbPostScheduleService`.
    gmb_post_schedule_min_lead_seconds: int = Field(default=300, alias="GMB_POST_SCHEDULE_MIN_LEAD_SECONDS")
    gmb_post_schedule_max_window_days: int = Field(default=30, alias="GMB_POST_SCHEDULE_MAX_WINDOW_DAYS")
    gmb_post_schedule_location_expiry_margin_seconds: int = Field(
        default=3600, alias="GMB_POST_SCHEDULE_LOCATION_EXPIRY_MARGIN_SECONDS"
    )
    gmb_post_schedule_image_expiry_margin_seconds: int = Field(
        default=3600, alias="GMB_POST_SCHEDULE_IMAGE_EXPIRY_MARGIN_SECONDS"
    )
    # Worker (`app/workers/post_schedule_worker.py`): a DB-scan worker — no
    # RabbitMQ — same shape as the reply-automation worker.
    gmb_post_schedule_poll_interval_seconds: float = Field(
        default=20.0, alias="GMB_POST_SCHEDULE_POLL_INTERVAL_SECONDS"
    )
    gmb_post_schedule_batch_size: int = Field(default=50, alias="GMB_POST_SCHEDULE_BATCH_SIZE")
    gmb_post_schedule_concurrency: int = Field(default=5, alias="GMB_POST_SCHEDULE_CONCURRENCY")
    # Fairness: at most this many due schedules PER LOCATION per pass.
    gmb_post_schedule_per_location_max_per_cycle: int = Field(
        default=2, alias="GMB_POST_SCHEDULE_PER_LOCATION_MAX_PER_CYCLE"
    )
    # A PUBLISHING row older than this is considered abandoned by a dead
    # worker and goes through stale-claim recovery. Must comfortably exceed the
    # post publish lock TTL + Google call budget.
    gmb_post_schedule_claim_ttl_seconds: int = Field(default=600, alias="GMB_POST_SCHEDULE_CLAIM_TTL_SECONDS")
    # Overdue grace: a SCHEDULED row more than this far past `scheduled_for`
    # becomes MISSED instead of being published late.
    gmb_post_schedule_overdue_grace_seconds: int = Field(
        default=900, alias="GMB_POST_SCHEDULE_OVERDUE_GRACE_SECONDS"
    )
    # Bounded scheduler attempts: how many times a schedule may be claimed
    # (initial claim + safe re-queues where publishing provably never began).
    gmb_post_schedule_max_claim_attempts: int = Field(default=3, alias="GMB_POST_SCHEDULE_MAX_CLAIM_ATTEMPTS")

    # --- GMB-10G: recurring post series (Sendlo-owned; rides on the 10F schedule) ---
    # Rolling materialization: occurrences exist only inside this horizon, never for
    # a whole (possibly indefinite) series, and never later than
    # `location Google-content expiry - GMB_POST_SCHEDULE_LOCATION_EXPIRY_MARGIN_SECONDS`.
    gmb_post_series_horizon_days: int = Field(default=7, alias="GMB_POST_SERIES_HORIZON_DAYS")
    # GMB-12H-2: the GLOBAL kill switch for consented auto-approval of
    # recurring-series posts. Off by default; when off nothing is ever approved
    # by the system (and already auto-approved schedules fail at fire time).
    # Turning it on only enables locations with AUTO_SERIES + an active consent
    # and series with approval_mode AUTO.
    gmb_post_auto_approval_enabled: bool = Field(default=False, alias="GMB_POST_AUTO_APPROVAL_ENABLED")
    # GMB-12I-1: owner-triggered PUBLISH_UNKNOWN verification (read-only Google
    # list). Verification is refused until `min_age` after the create attempt;
    # a candidate's Google createTime must fall in [attempt - before, attempt +
    # after]; listing is bounded to `max_pages` x `page_size` posts (an
    # incomplete scan never yields NOT_FOUND or a match). A NOT_FOUND result
    # unlocks "mark as not published" for `not_found_valid` seconds.
    gmb_post_verify_min_age_seconds: int = Field(default=300, ge=60, alias="GMB_POST_VERIFY_MIN_AGE_SECONDS")
    gmb_post_verify_window_before_seconds: int = Field(default=120, ge=0, le=600, alias="GMB_POST_VERIFY_WINDOW_BEFORE_SECONDS")
    gmb_post_verify_window_after_seconds: int = Field(default=300, ge=60, le=1800, alias="GMB_POST_VERIFY_WINDOW_AFTER_SECONDS")
    gmb_post_verify_max_pages: int = Field(default=5, ge=1, le=20, alias="GMB_POST_VERIFY_MAX_PAGES")
    gmb_post_verify_page_size: int = Field(default=100, ge=1, le=100, alias="GMB_POST_VERIFY_PAGE_SIZE")
    gmb_post_mark_not_published_window_seconds: int = Field(
        default=600, ge=60, le=3600, alias="GMB_POST_MARK_NOT_PUBLISHED_WINDOW_SECONDS"
    )
    # A slot closer than this to "now" is never created (no late/backfill drafts).
    gmb_post_series_min_generation_lead_seconds: int = Field(
        default=7200, alias="GMB_POST_SERIES_MIN_GENERATION_LEAD_SECONDS"
    )
    gmb_post_series_max_open_occurrences: int = Field(default=8, alias="GMB_POST_SERIES_MAX_OPEN_OCCURRENCES")
    gmb_post_series_max_awaiting_approval: int = Field(default=7, alias="GMB_POST_SERIES_MAX_AWAITING_APPROVAL")
    # Sendlo product/cost limit (not a Google limit): ACTIVE series per location.
    gmb_post_series_active_limit_per_location: int = Field(default=3, alias="GMB_POST_SERIES_ACTIVE_LIMIT_PER_LOCATION")
    # Circuit breaker: this many CONSECUTIVE failed (GENERATION_FAILED / FAILED /
    # UNKNOWN) or unapproved (EXPIRED) occurrences auto-pause the series.
    gmb_post_series_breaker_threshold: int = Field(default=3, alias="GMB_POST_SERIES_BREAKER_THRESHOLD")
    # Worker (`app/workers/post_series_worker.py`): a DB-scan worker, no RabbitMQ.
    gmb_post_series_poll_interval_seconds: float = Field(default=30.0, alias="GMB_POST_SERIES_POLL_INTERVAL_SECONDS")
    gmb_post_series_batch_size: int = Field(default=50, alias="GMB_POST_SERIES_BATCH_SIZE")
    # Draft generation calls the AI text + image providers (tens of seconds each).
    gmb_post_series_generation_concurrency: int = Field(default=2, alias="GMB_POST_SERIES_GENERATION_CONCURRENCY")
    gmb_post_series_per_location_generation_cap: int = Field(
        default=1, alias="GMB_POST_SERIES_PER_LOCATION_GENERATION_CAP"
    )
    gmb_post_series_generation_max_attempts: int = Field(default=3, alias="GMB_POST_SERIES_GENERATION_MAX_ATTEMPTS")
    gmb_post_series_generation_retry_delay_seconds: int = Field(
        default=1800, alias="GMB_POST_SERIES_GENERATION_RETRY_DELAY_SECONDS"
    )
    # A GENERATING claim older than this belongs to a dead worker (must exceed the
    # AI chain timeout + image budget).
    gmb_post_series_claim_ttl_seconds: int = Field(default=900, alias="GMB_POST_SERIES_CLAIM_TTL_SECONDS")
    # How often an ACTIVE series is re-examined for new slots to materialize.
    gmb_post_series_rescan_seconds: int = Field(default=600, alias="GMB_POST_SERIES_RESCAN_SECONDS")

    # --- GMB-AUDIT-1: Google Business Profile deep audit ---
    # See docs/GMB_AUDIT_ARCHITECTURE.md. The audit runs in its own worker
    # (`app/workers/gmb_audit_worker.py`); the API only queues it.
    gmb_audit_poll_interval_seconds: float = Field(default=5.0, alias="GMB_AUDIT_POLL_INTERVAL_SECONDS")
    gmb_audit_batch_size: int = Field(default=10, ge=1, alias="GMB_AUDIT_BATCH_SIZE")
    gmb_audit_concurrency: int = Field(default=2, ge=1, alias="GMB_AUDIT_CONCURRENCY")
    # A claim older than this belongs to a dead worker (must exceed the whole
    # collection + AI budget). Taken over and re-run from the start.
    gmb_audit_claim_ttl_seconds: int = Field(default=900, ge=60, alias="GMB_AUDIT_CLAIM_TTL_SECONDS")
    # Runs abandoned by a dead worker are retried this many times in total.
    gmb_audit_max_attempts: int = Field(default=3, ge=1, le=10, alias="GMB_AUDIT_MAX_ATTEMPTS")
    gmb_audit_create_rate_limit_per_minute: int = Field(default=5, ge=1, alias="GMB_AUDIT_CREATE_RATE_LIMIT_PER_MINUTE")
    # Collection bounds (Google read calls per audit).
    gmb_audit_review_max_pages: int = Field(default=10, ge=1, le=20, alias="GMB_AUDIT_REVIEW_MAX_PAGES")
    gmb_audit_post_max_pages: int = Field(default=5, ge=1, le=20, alias="GMB_AUDIT_POST_MAX_PAGES")
    gmb_audit_media_max_pages: int = Field(default=3, ge=1, le=10, alias="GMB_AUDIT_MEDIA_MAX_PAGES")
    # The Business Profile Performance API must be ENABLED in the Google Cloud
    # project before this is turned on; off -> Performance is UNAVAILABLE and
    # its domain shows INSUFFICIENT_DATA (never a zero score).
    gmb_audit_performance_enabled: bool = Field(default=False, alias="GMB_AUDIT_PERFORMANCE_ENABLED")
    gmb_performance_base_url: str = Field(
        default="https://businessprofileperformance.googleapis.com/v1", alias="GMB_PERFORMANCE_BASE_URL"
    )
    # --- Task 16: business analytics (docs/analytics/) ---
    # The daily Google performance sync, and the Google figures in /gmb/analytics. Needs the Performance API ENABLED in
    # the Cloud project. Off: the worker idles and those figures are "unavailable"; reviews, posts and automation
    # analytics use data that is synced anyway and stay available.
    gmb_analytics_enabled: bool = Field(default=False, alias="GMB_ANALYTICS_ENABLED")
    # Google allows Content to be stored for at most 30 days. 29, so the sweep has deleted a row before day 30.
    gmb_performance_retention_days: int = Field(default=29, ge=1, le=30, alias="GMB_PERFORMANCE_RETENTION_DAYS")
    # Days requested per sync. 400 covers a year-over-year view of 30 days; proven in production by the audit.
    gmb_performance_history_days: int = Field(default=400, ge=60, le=540, alias="GMB_PERFORMANCE_HISTORY_DAYS")
    # Google has no figures for the last few days; asking for them would return days that look empty.
    gmb_performance_lag_days: int = Field(default=3, ge=1, le=10, alias="GMB_PERFORMANCE_LAG_DAYS")
    gmb_performance_sync_interval_seconds: int = Field(
        default=86400, ge=3600, alias="GMB_PERFORMANCE_SYNC_INTERVAL_SECONDS"
    )
    gmb_performance_sync_jitter_seconds: int = Field(default=7200, ge=0, alias="GMB_PERFORMANCE_SYNC_JITTER_SECONDS")
    gmb_performance_keyword_interval_days: int = Field(
        default=7, ge=1, le=20, alias="GMB_PERFORMANCE_KEYWORD_INTERVAL_DAYS"
    )
    gmb_performance_keyword_max_pages: int = Field(default=5, ge=1, le=20, alias="GMB_PERFORMANCE_KEYWORD_MAX_PAGES")
    # Delay after a temporary failure: doubles per failure in a row. Google's Retry-After wins when it is longer.
    gmb_performance_retry_base_seconds: int = Field(default=900, ge=60, alias="GMB_PERFORMANCE_RETRY_BASE_SECONDS")
    gmb_performance_retry_max_seconds: int = Field(default=21600, ge=60, alias="GMB_PERFORMANCE_RETRY_MAX_SECONDS")
    gmb_performance_poll_interval_seconds: float = Field(default=60.0, alias="GMB_PERFORMANCE_POLL_INTERVAL_SECONDS")
    gmb_performance_batch_size: int = Field(default=50, ge=1, alias="GMB_PERFORMANCE_BATCH_SIZE")
    gmb_performance_concurrency: int = Field(default=3, ge=1, alias="GMB_PERFORMANCE_CONCURRENCY")
    gmb_performance_claim_ttl_seconds: int = Field(default=600, ge=60, alias="GMB_PERFORMANCE_CLAIM_TTL_SECONDS")
    gmb_analytics_rate_limit_per_minute: int = Field(default=120, ge=1, alias="GMB_ANALYTICS_RATE_LIMIT_PER_MINUTE")
    # GMB-AUDIT-2: read-only verification state and place action links. Each
    # needs its API enabled in the Cloud project (both are, for `sendlo`, since
    # 2026-10-10); a 403 SERVICE_DISABLED is recorded as UNAVAILABLE, never a
    # failed audit. Off -> the source is UNAVAILABLE without a Google call.
    gmb_audit_verification_enabled: bool = Field(default=True, alias="GMB_AUDIT_VERIFICATION_ENABLED")
    gmb_verifications_base_url: str = Field(
        default="https://mybusinessverifications.googleapis.com/v1", alias="GMB_VERIFICATIONS_BASE_URL"
    )
    gmb_audit_place_actions_enabled: bool = Field(default=True, alias="GMB_AUDIT_PLACE_ACTIONS_ENABLED")
    gmb_place_actions_base_url: str = Field(
        default="https://mybusinessplaceactions.googleapis.com/v1", alias="GMB_PLACE_ACTIONS_BASE_URL"
    )
    # Search keywords: pages (100 terms each) per period; two periods per audit.
    gmb_audit_keyword_max_pages: int = Field(default=3, ge=1, le=10, alias="GMB_AUDIT_KEYWORD_MAX_PAGES")
    # Retention boundary (see docs/GMB_AUDIT_ARCHITECTURE.md §Retention):
    # Google-derived evidence and the AI text that quotes it never outlive the
    # Business Profile Content window. Sendlo-generated results (outcomes,
    # scores) default to the same window until the pending legal/product
    # decision on long-term retention is made — raising it is that decision.
    gmb_audit_evidence_retention_days: int = Field(default=30, ge=1, le=30, alias="GMB_AUDIT_EVIDENCE_RETENTION_DAYS")
    gmb_audit_result_retention_days: int = Field(default=30, ge=1, alias="GMB_AUDIT_RESULT_RETENTION_DAYS")
    # AI layer: same three-way dispatch as GMB_POST_AI_PROVIDER — "template"
    # (deterministic, no AI call), "none" (deterministic), otherwise remote.
    gmb_audit_ai_provider: str = Field(default="template", alias="GMB_AUDIT_AI_PROVIDER")
    gmb_audit_ai_provider_timeout_seconds: float = Field(default=60.0, gt=0, alias="GMB_AUDIT_AI_PROVIDER_TIMEOUT_SECONDS")
    gmb_audit_ai_chain_timeout_seconds: float = Field(default=120.0, gt=0, alias="GMB_AUDIT_AI_CHAIN_TIMEOUT_SECONDS")
    gmb_audit_ai_max_output_tokens: int = Field(default=4000, ge=500, alias="GMB_AUDIT_AI_MAX_OUTPUT_TOKENS")

    # --- GMB-AUDIT-5: recurring audits + Action Center (see docs/GMB_AUDIT_ARCHITECTURE.md §12) ---
    # Recurring audits are OFF until explicitly enabled: every scheduled run is a full audit (Google read calls
    # and, when GMB_AUDIT_AI_PROVIDER is remote, one AI call). Off -> creating/resuming a schedule is refused
    # (409 SCHEDULES_DISABLED) and the worker queues nothing; existing schedules stay as they are.
    gmb_audit_schedules_enabled: bool = Field(default=False, alias="GMB_AUDIT_SCHEDULES_ENABLED")
    # Cost guard: schedules per user (one per location is enforced separately by a unique index).
    gmb_audit_schedule_max_per_user: int = Field(default=10, ge=1, le=100, alias="GMB_AUDIT_SCHEDULE_MAX_PER_USER")
    # Circuit breaker: this many scheduled runs failing in a row auto-pauses the schedule.
    gmb_audit_schedule_breaker_threshold: int = Field(default=3, ge=1, le=10, alias="GMB_AUDIT_SCHEDULE_BREAKER_THRESHOLD")
    gmb_audit_schedule_batch_size: int = Field(default=20, ge=1, le=200, alias="GMB_AUDIT_SCHEDULE_BATCH_SIZE")
    gmb_audit_followup_batch_size: int = Field(default=50, ge=1, le=500, alias="GMB_AUDIT_FOLLOWUP_BATCH_SIZE")

    # --- GMB-AUDIT-6.1: Google Places API (New) client (app/services/places_client.py) ---
    # A server-side API key billed to Sendlo's Cloud project — never sent to a browser, never NEXT_PUBLIC_*.
    # SecretStr: the value never appears in a repr, a settings dump or a traceback.
    google_places_api_key: SecretStr = Field(default=SecretStr(""), alias="GOOGLE_PLACES_API_KEY")
    # OFF by default and NOT implied by a key being present: every Places request is billed. Off -> the client
    # refuses before any network call.
    gmb_places_enabled: bool = Field(default=False, alias="GMB_PLACES_ENABLED")
    gmb_places_base_url: str = Field(default="https://places.googleapis.com/v1", alias="GMB_PLACES_BASE_URL")
    # Whole-request timeout (connect is capped lower inside the client).
    gmb_places_timeout_seconds: float = Field(default=10.0, gt=0, le=30, alias="GMB_PLACES_TIMEOUT_SECONDS")
    # Requests per UTC day across the whole service (atomic Redis counter). 0 refuses everything. Exhaustion
    # refuses the request; nothing is queued for later.
    gmb_places_daily_request_budget: int = Field(default=100, ge=0, le=100_000, alias="GMB_PLACES_DAILY_REQUEST_BUDGET")

    # --- GMB-AUTOFIX-P2: business-description fixes (app/services/fix/, app/workers/gmb_fix_worker.py) ---
    # OFF by default in every environment. Off -> no proposal can be created, edited, approved or retried, the
    # Action Center never offers AI_PROPOSAL, and the worker never calls Google. Reads, reject and cancel stay
    # available so an owner can always see and stop their own fixes.
    gmb_fix_enabled: bool = Field(default=False, alias="GMB_FIX_ENABLED")
    # --- GMB-AUTOFIX-P3: services fixes (`serviceItems`). OFF by default; off (or unreadable) -> no services
    # proposal, approval or Google write. Proposals, options and approval need only this flag (they never write);
    # EXECUTION and scheduling need BOTH this and GMB_FIX_ENABLED (P3.6). Neither flag ever enables the other kind:
    # P2 description fixes behave exactly as before whatever this is. Enabling it is a separately authorised
    # release step (P3.10), like GMB_FIX_ENABLED.
    gmb_services_fix_enabled: bool = Field(default=False, alias="GMB_SERVICES_FIX_ENABLED")
    # --- GMB-AUTOFIX M2.1: dedicated, versioned secret for Google location resource keys
    # (`app/services/fix/resource_key.py`, which documents the format and the two-phase rotation). NO default and no
    # fallback: with GMB_FIX_ENABLED or GMB_SERVICES_FIX_ENABLED on, a missing or invalid value stops API startup and
    # refuses proposal creation; with both off nothing is required. Never reuse TOKEN_ENCRYPTION_KEY.
    #   GMB_FIX_RESOURCE_KEY_SECRETS="v1:<urlsafe-base64, >= 32 bytes>[,v2:<...>]"
    #   GMB_FIX_RESOURCE_KEY_CURRENT="v1"
    gmb_fix_resource_key_secrets: SecretStr = Field(default=SecretStr(""), alias="GMB_FIX_RESOURCE_KEY_SECRETS")
    gmb_fix_resource_key_current: str = Field(default="", alias="GMB_FIX_RESOURCE_KEY_CURRENT")
    # AI proposals per location per UTC calendar month. Every provider call counts (failures and regenerations
    # included); owner-written text, owner edits, approval and execution never do. 0 disables AI proposals.
    gmb_fix_proposals_per_location_per_month: int = Field(
        default=20, ge=0, le=1000, alias="GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH"
    )
    # Google Business Profile Content (the before-value) and the proposed/approved text are cleared no later
    # than this many days (Google's API policy caps stored Content at 30 days; owner decision D4).
    gmb_fix_content_retention_days: int = Field(default=30, ge=1, le=30, alias="GMB_FIX_CONTENT_RETENTION_DAYS")
    # Non-content fix metadata (status, codes, hashes, timestamps) and the event log (D4, subject to legal review).
    gmb_fix_metadata_retention_days: int = Field(default=365, ge=30, le=365, alias="GMB_FIX_METADATA_RETENTION_DAYS")
    # An unapproved proposal expires after this many days and can no longer be approved or executed.
    gmb_fix_proposal_max_age_days: int = Field(default=7, ge=1, le=29, alias="GMB_FIX_PROPOSAL_MAX_AGE_DAYS")
    # Worker: attempts per approved fix (rate limits and transient failures), then FAILED (retryable by the owner).
    gmb_fix_max_attempts: int = Field(default=3, ge=1, le=10, alias="GMB_FIX_MAX_ATTEMPTS")
    # `template` (no provider call; dev/CI default), `none` (AI proposals refused) or `remote` (the shared chain).
    gmb_fix_ai_provider: str = Field(default="template", pattern="^(template|none|remote)$", alias="GMB_FIX_AI_PROVIDER")
    gmb_fix_ai_provider_timeout_seconds: float = Field(default=30.0, gt=0, le=120, alias="GMB_FIX_AI_PROVIDER_TIMEOUT_SECONDS")
    gmb_fix_ai_chain_timeout_seconds: float = Field(default=60.0, gt=0, le=240, alias="GMB_FIX_AI_CHAIN_TIMEOUT_SECONDS")
    gmb_fix_ai_max_output_tokens: int = Field(default=800, ge=100, le=4000, alias="GMB_FIX_AI_MAX_OUTPUT_TOKENS")
    # Google allows 10 profile edits per minute per profile; Sendlo budgets at most this many write requests
    # (validateOnly AND the real PATCH each count) per location per minute.
    gmb_fix_edits_per_minute_per_location: int = Field(default=6, ge=1, le=6, alias="GMB_FIX_EDITS_PER_MINUTE_PER_LOCATION")
    gmb_fix_poll_interval_seconds: float = Field(default=10.0, gt=0, alias="GMB_FIX_POLL_INTERVAL_SECONDS")
    gmb_fix_batch_size: int = Field(default=10, ge=1, le=100, alias="GMB_FIX_BATCH_SIZE")
    # A lease older than this belongs to a dead worker: re-queued, or UNKNOWN if the Google write may have started.
    gmb_fix_claim_ttl_seconds: int = Field(default=300, ge=60, alias="GMB_FIX_CLAIM_TTL_SECONDS")
    # A proposal stuck in GENERATING (crashed API process) longer than this is FAILED; its quota unit stays spent.
    gmb_fix_generation_timeout_seconds: int = Field(default=600, ge=60, alias="GMB_FIX_GENERATION_TIMEOUT_SECONDS")
    # After Google accepts an edit that is still under Google's review: re-check on backoff for this many days.
    gmb_fix_pending_recheck_days: int = Field(default=30, ge=1, le=30, alias="GMB_FIX_PENDING_RECHECK_DAYS")
    gmb_fix_create_rate_limit_per_minute: int = Field(default=10, ge=1, alias="GMB_FIX_CREATE_RATE_LIMIT_PER_MINUTE")

    # --- AI-COMMON-5: cross-service provider-configuration read ---
    # Review Service remains the ONE persistent provider-config source of
    # truth (`review.ai_provider_configs`, admin-managed). GMB reads the
    # EFFECTIVE chain via its own internal peer-service credential (the
    # same shared `admin_service_credential` from `BaseServiceSettings` —
    # no second secret introduced) and resolves the actual provider API
    # key locally (`gmb_*_api_key` above) — see
    # app/services/ai/remote_provider_config.py's module docstring.
    review_service_url: str = Field(
        default="http://review-service:8000", alias="REVIEW_SERVICE_URL"
    )

    @field_validator("gmb_places_base_url")
    @classmethod
    def _validate_places_base_url(cls, value: str) -> str:
        """GMB-AUDIT-6.1: the API key travels in a header to this host, so it must be HTTPS (no query, no
        fragment, no credentials) — a misconfiguration fails at startup, never by sending the key in clear."""
        from urllib.parse import urlsplit

        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or parts.username:
            raise ValueError("GMB_PLACES_BASE_URL must be an https:// URL without query, fragment or credentials")
        return value.rstrip("/")

    @field_validator("review_service_url")
    @classmethod
    def _validate_review_service_url(cls, value: str) -> str:
        """AI-COMMON-6: minimal, deterministic SSRF-adjacent hardening —
        this value is deployment configuration only (never derived from a
        request, a customer, or any runtime input; `ReviewServiceClient`
        always appends the same compile-time-constant internal path, see
        that module), so the goal here is catching an operator
        misconfiguration at startup, not defending against a hostile
        caller. Deliberately does NOT require a public-looking hostname —
        Docker service DNS names like `http://review-service:8000` and
        `http://localhost:8000` must keep working."""
        stripped = value.strip()
        if not stripped.startswith(("http://", "https://")):
            raise ValueError("REVIEW_SERVICE_URL must start with http:// or https://")
        if len(stripped) <= len("https://"):
            raise ValueError("REVIEW_SERVICE_URL must include a host")
        return stripped

    # AI-COMMON-6: bounded so a misconfigured value can neither leave a
    # request waiting forever (too large) nor make every call spuriously
    # fail against real network latency (too small / zero / negative).
    # 60s upper bound is generous relative to the 10s default — well
    # above realistic internal-network latency, while still finite.
    review_service_call_timeout_seconds: float = Field(
        default=10.0, alias="REVIEW_SERVICE_CALL_TIMEOUT_SECONDS", gt=0, le=60.0
    )
    # Conservative TTL: admin-driven config changes are rare, so a cached
    # copy being up to this many seconds stale after a change is an
    # accepted, explicit trade-off (see remote_provider_config.py) —
    # short enough that a real config change is live for callers within
    # about a minute, long enough that a normal request volume never
    # triggers more than one Review Service round trip per minute.
    review_service_config_cache_ttl_seconds: float = Field(
        default=60.0, alias="REVIEW_SERVICE_CONFIG_CACHE_TTL_SECONDS"
    )
    # AI-COMMON-5 FIX-A: bounds how long a cached chain may be served
    # AFTER it goes stale (age > TTL above) while Review Service refresh
    # attempts keep failing. Below this bound, a prolonged Review Service
    # outage degrades gracefully (last-known-good chain still serves);
    # beyond it, GMB stops trusting a configuration old enough that it may
    # no longer reflect Review Service's intent, and generation reports
    # itself unavailable rather than running on indefinitely-stale
    # provider/model/enabled data — see
    # app/services/ai/remote_provider_config.py's module docstring.
    review_service_config_max_stale_seconds: float = Field(
        default=300.0, alias="REVIEW_SERVICE_CONFIG_MAX_STALE_SECONDS"
    )
    # AI-COMMON-6: after a failed refresh attempt, suppresses further
    # refresh ATTEMPTS (never the underlying bounded-stale serving policy
    # above) for this many seconds — the fix for the refresh-storm/
    # request-level-hammering gap AI-COMMON-5 FIX-A intentionally left
    # open. Cooldown only controls whether `RemoteProviderConfigCache`
    # calls Review Service again; it never resets `_cached_at`, never
    # extends the max-stale bound, and is cleared immediately by the next
    # successful refresh. A short fixed value (not exponential backoff)
    # is sufficient here — see remote_provider_config.py's module
    # docstring for the full single-flight + cooldown design.
    review_service_config_refresh_failure_cooldown_seconds: float = Field(
        default=5.0, alias="REVIEW_SERVICE_CONFIG_REFRESH_FAILURE_COOLDOWN_SECONDS", gt=0
    )

    @model_validator(mode="after")
    def _reject_example_secrets_in_production(self) -> "Settings":
        """API, workers and migrations all load these settings, so none of them starts with a published secret."""
        reject_example_secrets(
            self, "jwt_secret_key", "admin_service_credential", "token_encryption_key", "minio_secret_key"
        )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached `Settings` instance for gmb-service."""
    return Settings()
