# Sendlo Common AI — Architecture Audit

**Status:** AUDIT ONLY — no code, schema, dependency, Docker, Nginx, CI, or env changes made. `git status` is clean at the end of this phase.
**Date:** 2026-09-13
**Method:** direct code inspection of the repo on `main`. Baseline commits below. Cross-checked against `docs/architecture/*` and `AGENTS.md`.

## 1. Baseline

| Repo area | Commit | Notes |
|---|---|---|
| `main` HEAD | `a46184d` | "updated the review services with the business context" |
| `review-service` (last touching commit) | `a46184d` | Alembic head `f6a2b8d43c91` (`optional_customer_words`) |
| `gmb-service` (last touching commit) | `bf73583` | "Complete Phase 0C reliability and observability remediation". Alembic head `f2dabaa20990` (`review_retention_compliance`) |
| `shared-lib` (last touching commit) | `5993b72` | "updated admin services and review services" |
| Working tree | clean | `git status --short` empty at audit start and end |
| Branches | `main` only (+ `origin/main`) | no in-flight feature branches |
| CI | `.github/workflows/ci.yml`, one workflow | `shared-lib-tests` job + `service-tests` matrix (11 services incl. review-service and gmb-service). **No Docker image build step exists anywhere in CI** — it only runs `docker compose up` for infra (Postgres/Redis/RabbitMQ/MinIO) and installs/pytests each service natively. `whatsapp-service` has its own test suite but no matrix entry (pre-existing gap, unrelated to AI). |
| Docker Compose | `docker-compose.yml` (46 blocks: infra + 11 API services + ~20 worker containers) + `docker-compose.override.yml` (dev ports) + `docker-compose.ci.yml` (CI-only overlay) | Services get config via `env_file: ./<service>/.env`, not inline env blocks. No AI var appears in any compose file. |
| Deployment | `infra/nginx/conf.d/sendlo.conf` (reverse proxy only, one upstream per service, Docker DNS for discovery, no service mesh/mTLS) | `/api/v1/internal/*` has no public Nginx location on any service — internal-only by network position. |

No dirty tree, no migration drift, no surprise state. Proceeding.

## 2. Current AI Implementations — inventory

Global grep across the monorepo for AI/LLM/provider/prompt/completion terms resolves to **exactly one place with real implementation**: `review-service/app/services/ai/`. Everywhere else:

- **gmb-service**: **zero** AI code. Confirmed by full grep of `app/`, `alembic/`, `tests/`, `requirements.txt` for `openai|gemini|xai|grok|genai|llm|provider|generator|completion|reply|post`. Every "AI" hit is a forward-looking code comment ("Phase 3+", "Phase 5", "no AI generation yet") or a Google-synced field (`google_reply_comment`, `google_reply_state` — Google's own existing reply data pulled down by sync, not Sendlo-generated content). No AI SDK dependency, no AI env var, no AI model, no AI endpoint, no AI service class, no AI migration, no AI test. `gmb-service/README.md`-equivalent claims ("AI review-reply automation") do not exist as a file and are not corroborated by any code — the root `README.md`'s one-line service description is stale.
- **shared-lib**: **zero** AI code. It is deliberately "no business logic" (its own module docstring) — config, DB session/migrations, Redis cache/rate-limit, RabbitMQ event bus + registry, JWT/argon2/Fernet security primitives, response envelope, exception handlers, structured logging, templates, usage-gating. The only place shared-lib "knows about" AI at all is the **event schema layer**: `event_bus/events.py` types review-service's own `review.review_generated`/`review.questionnaire_published` payloads, which carry fields like `generated_by: Literal["MANUAL","AI"]` and `provider: str` — pure typed payload shape, not AI logic.
- **every other service** (auth, instagram, automation, webhook, payment, analytics, admin, usage, notification, whatsapp): no AI-related code found.
- **review-service**: full working implementation — port/adapter/router architecture, two real provider adapters (OpenAI, Gemini) plus an xAI adapter (OpenAI-compatible, subclasses `OpenAIAdapter`), a deterministic non-AI "template" fallback mode, DB-backed admin-controlled provider configuration, and two independent consumers of the same router machinery (customer review generation — RC-4/AI-1; questionnaire draft generation — RC-2-AI). This is documented in full in `docs/REVIEW_COLLECTOR_RC0_AUDIT.md`'s "RC-2 AI as built" / "RC-4 as built" sections; this audit re-verified it against the live code rather than trusting that doc.

## 3. Review Service AI Architecture (verified against code)

### 3.1 Call chain

**Review generation** (customer-facing, public endpoint, per session):
```
api/v1/public/review_generation.py::generate_review  (POST /{public_token}/review)
  → ReviewGenerationService.generate() → ._run_generation()      [services/review_generation_service.py]
      (Redis lock "review-gen:{session_id}" → build ReviewGenerationInput server-side)
  → self._generator.generate(inp)            — a ReviewGenerator (Protocol)
      resolved once at DI-time by factory.get_review_generator()  [services/ai/factory.py]
  → RouterReviewGenerator.generate()          [services/ai/router_generators.py]
  → ProviderRouter.run()                      [services/ai/router.py]
  → plan.adapter.complete(...)                [services/ai/providers/base.py — ABC]
  → OpenAIAdapter / GeminiAdapter / XAIAdapter(OpenAIAdapter)
  → SDK: client.chat.completions.create(...)  (OpenAI/xAI)  or  client.aio.models.generate_content(...) (Gemini)
```
If `REVIEW_AI_PROVIDER=template`, the chain short-circuits to `TemplateReviewGenerator` — no router, no SDK, no network call.

**Questionnaire draft generation** (config-time, owner/admin-triggered, never on the public customer path — asserted by a test that counts generator invocations across the whole public flow as zero):
```
QuestionnaireDraftService._generate()  [services/questionnaire_draft_service.py]
  → self._generator.generate(inp)  — a QuestionnaireGenerator, from factory.get_questionnaire_generator()
  → RouterQuestionnaireGenerator.generate()  [services/ai/router_generators.py]
  → ProviderRouter.run()  (same class instance shape as review path)
  → same adapters, with json_schema set (structured output)
```

### 3.2 Abstractions (exact fields, verbatim from code)

Two domain-specific port/dataclass pairs (deliberately *not* unified into one generic type):

- `ReviewGenerator` (Protocol) — `async generate(inputs: ReviewGenerationInput) -> ReviewGenerationResult`
  - `ReviewGenerationInput` (frozen dataclass): `rating, business_name, niche, location_name, areas_served[], services[], qa: GroundedAnswer[], customer_words, brand_tone, preferred_terminology{}, emphasize[], avoid[], review_writing_preferences, additional_instructions, business_description, max_chars=1200, staff_name`
  - `GroundedAnswer`: `question_prompt, answer_text, kind`
  - `ReviewGenerationResult`: `text, provider, model, prompt_tokens, completion_tokens`
- `QuestionnaireGenerator` (Protocol) — `async generate(inputs: QuestionnaireGenerationInput) -> QuestionnaireGenerationResult`
  - `QuestionnaireGenerationInput`: `service_name, service_slug, business_name, niche, business_description, location_name, areas_served[], brand_tone, preferred_terminology{}, emphasize[], avoid[], review_writing_preferences, additional_instructions, objective, max_questions=12`
  - `GeneratedQuestion` / `GeneratedOption`, `QuestionnaireGenerationResult{questions[], provider, model, prompt_tokens, completion_tokens}`

Below both, one **provider-neutral, domain-agnostic** contract already exists (`services/ai/providers/base.py`):
- `ProviderAdapter` (ABC): `name: str`; `async complete(*, model, system, user, max_output_tokens, timeout_seconds, json_schema=None) -> AdapterResult`
- `AdapterResult` (frozen dataclass): `text, parsed, model, prompt_tokens, completion_tokens, finish_reason` (normalized `"stop"|"length"|"content_filter"|"other"`), `request_id`

All plain dataclasses — no Pydantic, no coupling to API schemas or SDK response shapes. **This is the layer this audit recommends extracting.**

### 3.3 Provider router — selection, fallback, config

- **Config model** (`models/ai_provider_config.py`, table `review.ai_provider_configs`): `provider (String16), model (String128), enabled (bool, default True), priority (int)`. Unique on both `provider` and `priority`. **No `is_default` column** — lowest-priority enabled row is the de facto default, matching the requested contract exactly.
- **Selection** (`services/ai/factory.py`, `provider_factory.py`): `template` mode short-circuits everything. Otherwise: read enabled rows ordered by `priority asc` → `has_usable_provider()` checks each has its env API key present (`api_key_for()`: `OPENAI→REVIEW_OPENAI_API_KEY`, `GEMINI→REVIEW_GEMINI_API_KEY`, `XAI→REVIEW_XAI_API_KEY`) → `build_router()` constructs `ProviderPlan`s, skipping any row without a key or whose SDK import fails. No usable provider → `_UnconfiguredReviewGenerator` (`.generate()` raises `NotImplementedError`, mapped to a clean 502, nothing persisted).
- **Fallback policy** (`services/ai/router.py::ProviderRouter.run`, sequential, one logical attempt per provider — confirmed by test `test_one_logical_attempt_per_provider_no_internal_retry`):
  - Transient (`TIMEOUT, CONNECTION_ERROR, RATE_LIMITED, SERVER_ERROR, PROVIDER_UNAVAILABLE`) → next provider.
  - Provider-config problem (`MODEL_UNAVAILABLE, AUTHENTICATION_ERROR, CONFIGURATION_ERROR`) → skip, continue, never retried.
  - Output problem (`MALFORMED_OUTPUT, VALIDATION_ERROR`, raised as `AIOutputRejected` from the caller's `validate` callback) → **exactly one** more provider allowed, then stop.
  - Terminal (`SAFETY_REFUSAL, INVALID_REQUEST`) → raise immediately, zero fallback.
  - Empty plan list → `ProviderError(NO_PROVIDER)`.
- **Retry**: never retries the *same* provider at any layer — SDK-level retries are explicitly disabled (`AsyncOpenAI(max_retries=0)`, Gemini `HttpRetryOptions(attempts=1)`).

### 3.4 Timeout / deadline (confirmed exact values)

| Constant | Value | Enforced where |
|---|---|---|
| `REVIEW_AI_PROVIDER_TIMEOUT_SECONDS` | 15.0 | per-provider budget inside `ProviderRouter.run` |
| `REVIEW_AI_CHAIN_TIMEOUT_SECONDS` | 45.0 | whole-chain deadline inside `ProviderRouter.run` |
| `REVIEW_AI_LOCK_TTL_MARGIN_SECONDS` | 40 | added to chain timeout for the Redis lock TTL |
| `QUESTIONNAIRE_AI_PROVIDER_TIMEOUT_SECONDS` / `..._CHAIN_TIMEOUT_SECONDS` | 15.0 / 45.0 | same shape, separate knobs |

Layers: `ProviderRouter` clamps `per_provider = max(1.0, per)`, `chain = max(per_provider, chain)`; computes an absolute deadline once at `run()` entry; each adapter call wrapped in `asyncio.wait_for(..., per+1.0)`; **one more** outer `asyncio.wait_for(..., chain+5.0)` around the whole generator call in `ReviewGenerationService`/`QuestionnaireDraftService`, documented in-code as "a hard safety net above the router's own deadline — never the operative bound." Redis lock TTL = chain + margin = 85s default, sized to outlive the entire critical section (provider chain + outer slack + DB commit).

### 3.5 Error taxonomy (`services/ai/errors.py`)

`AIErrorKind` (StrEnum, ≤32 chars, persisted verbatim): transport-fallback (`TIMEOUT, CONNECTION_ERROR, RATE_LIMITED, SERVER_ERROR, PROVIDER_UNAVAILABLE`), provider-skip (`MODEL_UNAVAILABLE, AUTHENTICATION_ERROR, CONFIGURATION_ERROR`), output-fallback (`MALFORMED_OUTPUT, VALIDATION_ERROR`), terminal (`SAFETY_REFUSAL, INVALID_REQUEST`), `NO_PROVIDER`, `UNKNOWN`. `ProviderError{kind, provider, model, detail}` — adapters must never put raw SDK exception text into `detail` (key/body leak risk). `AIOutputRejected{malformed, reason}` for the domain validator's rejection path.

### 3.6 Validation, caps, persistence, locking

- `review_validation.py::validate_review_output` — **plausibility/anti-garbage only, explicitly not factuality verification**: empty/too-short(<20)/too-long(>max_chars)/control-chars/lexical-overlap-against-a-grounded-corpus (customer words, Q&A answers, services, business/niche/location names — `business_description` deliberately excluded so marketing copy can't ground fabrication) with `min_overlap_ratio=0.35`.
- Caps: `REVIEW_AI_MAX_GENERATIONS_PER_SESSION=3` (successes only), `REVIEW_AI_MAX_ATTEMPTS_PER_SESSION=10` (all attempts), `REVIEW_AI_OUTPUT_MAX_CHARS=1200`, `REVIEW_AI_CONTEXT_MAX_CHARS=8000`, `REVIEW_AI_FIELD_MAX_CHARS=2000`, `REVIEW_AI_MAX_OUTPUT_TOKENS=600`.
- Persistence: `generated_reviews` (append-only per-attempt row, `unique(session_id, attempt)`, partial-unique `is_current`, redacted `input_snapshot` JSONB, sha256 `input_hash`, provider/model/token metadata). `questionnaire_generation_attempts` (append-only diagnostic log) + AI provenance columns on `question_set_versions` (unredacted `generation_input_snapshot`, since it's config-time, not customer PII).
- Redis lock: key `review-gen:{session_id}` (via `shared-lib`'s `RedisClient.acquire_idempotency_lock`, prefixed `idempotency:review-gen:{id}`, `SET NX EX`), TTL 85s, guards the whole critical section. DB partial-unique index on `is_current` is the backstop if the lock backend is down (fail-open with a correctness backstop, not fail-closed).

### 3.7 Health

`app/main.py::_ai_generation_ready()` — **zero network calls**, config-presence only: `template` mode → always healthy; else load enabled provider configs and check `has_usable_provider()`. Any exception caught, logged, returns `False`, never raised. Explicitly documented: "does NOT mean a provider API was successfully reached."

### 3.8 Admin/provider config API

`GET/PUT /api/v1/internal/review/ai/providers`, gated by `build_admin_service_auth_dependency` (`ADMIN_SERVICE_CREDENTIAL`), no public Nginx location. `PUT` body has `extra="forbid"` and a service-level re-check rejecting any `api_key/apikey/key/secret/token` field — a secret can never enter this table through this API, by construction. **`admin-service` already proxies this end-to-end** (`admin-service/app/clients/review_service_client.py::get_ai_providers/replace_ai_providers`) — the Super Admin AI-provider chain UI has a working backend path today for review-service.

### 3.9 Questionnaire vs review generation

Two independent Protocols/dataclasses/persistence models, **sharing** the `ProviderRouter` class and its fallback/deadline engine via two thin wrapper classes (`RouterReviewGenerator`, `RouterQuestionnaireGenerator` in `router_generators.py`) that differ only in: prompt-builder function, the `validate` callback wired into the router's one-fallback gate, and post-processing. Questionnaire uses `json_schema` (structured output); review does not (free prose). This wrapper-per-domain pattern, not a single generic generator, is the shape this audit recommends replicating for GMB.

### 3.10 Template generator (non-AI stub)

`TemplateReviewGenerator` / `TemplateQuestionnaireGenerator` are deterministic structural stubs (docstrings: "NOT a language model"), selected as a **mutually exclusive top-level mode** (`REVIEW_AI_PROVIDER=template`), not a fallback the router reaches for mid-chain. This is what makes `/health` always green in default dev/CI without any key.

### 3.11 Test architecture (13 AI-related files)

Layered exactly along the port/adapter/router/domain boundary: `test_ai_prompts.py`, `test_ai_provider_adapters.py` (fake-SDK unit tests per adapter incl. full exception→`AIErrorKind` mapping), `test_ai_provider_config_api.py` (HTTP-level, incl. the "no key field ever leaks" assertion), `test_ai_provider_factory.py`, `test_ai_router.py` (fake-adapter unit tests of every fallback/terminal/deadline rule), `test_ai_router_generators.py`, `test_review_validation.py`, `test_template_generator.py`, `test_ai_health.py`, `test_review_generation_service.py` (881 lines, full integration), `test_questionnaire_draft_service.py` (429 lines, full integration), `test_real_provider_smoke.py` (opt-in, `REVIEW_SMOKE_REAL_PROVIDERS=1`, makes real paid calls to all three providers to prove the whole chain against live SDKs — explicitly skipped by default).

### 3.12 Classification — SHARED CANDIDATE vs REVIEW-SPECIFIC vs QUESTIONNAIRE-SPECIFIC

| Component | Classification |
|---|---|
| `providers/base.py` (`ProviderAdapter`, `AdapterResult`) | **SHARED CANDIDATE** — zero domain knowledge |
| `providers/openai_adapter.py`, `gemini_adapter.py` (incl. xAI) | **SHARED CANDIDATE** — provider SDK ownership, zero domain knowledge |
| `errors.py` (`AIErrorKind`, `ProviderError`, `AIOutputRejected`) | **SHARED CANDIDATE** — already provider- and domain-neutral |
| `router.py` (`ProviderRouter`, `ProviderPlan`) | **SHARED CANDIDATE** — fallback/deadline engine, domain-neutral |
| `provider_factory.py` (`has_usable_provider`, `api_key_for`, `build_router`) | **SHARED CANDIDATE in spirit, review-Settings-coupled today** — needs a thin generalization (accept a `list[ProviderConfigEntry]`, not a Settings object) before it can move |
| `port.py`/`input.py` (`ReviewGenerator`, `ReviewGenerationInput`, ...) | **REVIEW-SPECIFIC** |
| `questionnaire_port.py`/`questionnaire_input.py` | **QUESTIONNAIRE-SPECIFIC** |
| `prompts.py` | **REVIEW-SPECIFIC + QUESTIONNAIRE-SPECIFIC** (two prompt-builder functions, both domain wording/rules) |
| `review_validation.py` | **REVIEW-SPECIFIC** (grounding rules) |
| `router_generators.py` | **Pattern to replicate, not code to share** — ~40 lines per domain, thin enough that copying the pattern into a `GMBReviewReplyGenerator`/`GMBPostGenerator` wrapper is cheaper and safer than a generic base class |
| `models/ai_provider_config.py` + repository + `ai_provider_config_service.py` + `api/v1/internal/ai_providers.py` | **SHARED CANDIDATE for the *code shape*, single-owned for the *data*** — see §9 |
| `generated_reviews`, `questionnaire_generation_attempts`, `question_set_versions` AI columns | **REVIEW/QUESTIONNAIRE-SPECIFIC** — stay in review-service, unconditionally |
| Redis lock (`review-gen:{id}`), rate limiting | **REVIEW-SPECIFIC** — already correctly excluded from `services/ai/`, lives in `review_generation_service.py` |
| `/health`'s `_ai_generation_ready` wiring | **Pattern to replicate** (a `has_usable_provider()` call against the service's own config), not shared code — each service's `/health` composes its own dependency dict |

## 4. GMB AI Requirements Audit

GMB service is **not** a partial implementation to migrate — it is a genuine clean slate. What exists today that a common AI capability would consume as *input* or use as a *gate*:

- `GmbBusinessContext` (table `gmb_business_context`): `business_name, category, description, brand_tone, language, brand_instructions, forbidden_topics[], preferred_phrases[], sign_off, escalation_contact` — admin-entered, docstring states "AI must never write to this table," structurally parallel to review-service's business-context concept (owner/admin-authored, AI-consumed-only).
- `GmbAutomationSettings` (table `gmb_automation_settings`): `status` (`AUTOMATION_ENABLED`/`DISABLED` kill switch), `auto_reply_min_rating`/`auto_reply_max_rating` (int gates, default 3-5) — pure config, no generation logic. This is the natural home for a future "auto-generate but require human publish" vs "fully automatic" toggle, exactly as review-service's questionnaire draft/publish split already separates generation from going live.
- `GmbReview.reply_state` (plain string, default `"DISCOVERED"` only today) — docstring names unused future values (`GENERATING, VALIDATING, PUBLISHED, FLAGGED_OWNER`) that map directly onto an AI reply generation state machine, but none of that machinery exists yet.
- `GmbReview.comment` / `star_rating` — the input a reply generator would ground against, already synced.
- `gmb_review_discovered_queue` — declared in config, explicitly unconsumed, documented as reserved for a future AI worker.

Per Section 4's requested per-use-case breakdown, **conceptually** (no implementation, no Google API design in this document):

**A. Review reply generation**
- INPUT: `GmbReview.comment` + `star_rating`, `GmbBusinessContext` fields, location name, service/niche info (once GMB models one — currently absent), response tone/terminology from context.
- OUTPUT: reply text only (Google's reply API takes plain text, no structured fields).
- VALIDATION: length (Google enforces a server-side cap — verify at implementation time, do not assume a number here), no invented facts/claims, no inappropriate content, no keyword stuffing — same *shape* of plausibility check as `review_validation.py`, different grounding corpus (the Google review text + business context, not a questionnaire).
- PERSISTENCE: an append-only attempt table mirroring `generated_reviews`' shape (attempt/status/is_current/provider/model/tokens/input_hash/redacted snapshot), new to GMB.
- AUTHORIZATION: business owner via GMB's existing JWT dependency; publishing to Google (separate concern, not this audit) would need its own explicit authorization gate.
- CONTEXT: `GmbBusinessContext`, read-only.
- PRIVACY: the Google review text is third-party (the reviewer's) content passing to an LLM provider — flag explicitly to the business owner in any future consent/ToS surface; out of scope to design here.
- EXPECTED LATENCY: owner-facing, not real-time-customer-facing like Review Collector — a 45s/15s budget is still reasonable but less punishing than the customer flow.
- RETRY/FALLBACK: same policy as review-service (sequential fallback, one output-fallback allowance, terminal errors stop).

**B. Google Business Profile post generation**
- INPUT: business context, post type/category (event/offer/update — GMB's official taxonomy, to be verified against Google's current API at implementation time, not assumed here), optional CTA/offer/event fields.
- OUTPUT: post text + CTA + optional title, structured (not free prose) — a genuine `json_schema` structured-output use case, same technique questionnaire generation already uses.
- VALIDATION: policy compliance (no restricted content per Google's posting policies — verify at implementation time), length, CTA validity against Google's allowed CTA set.
- PERSISTENCE: new GMB-owned attempt table, same append-only shape.
- AUTHORIZATION: business owner.
- CONTEXT: `GmbBusinessContext` + explicit per-post input (offer details, event dates) the owner supplies — not inferred.
- PRIVACY: no third-party content involved (unlike reviews) — lower sensitivity than A.
- EXPECTED LATENCY: fully owner-initiated, not time-critical — the loosest budget of any AI use case in this audit.
- RETRY/FALLBACK: same policy as A.

No Google API integration, no exact field list beyond what's stated above, and no full GMB product design is proposed here — per the instructions, this section identifies AI requirements only.

## 5. Shared vs Domain-Specific Boundary

Confirmed against the actual code (not the prompt's starting hypothesis, which this audit validates and mostly confirms with one correction):

**SHARED (move to a common capability):** provider adapters (OpenAI/Gemini/xAI), `ProviderRouter` + `ProviderPlan`, `AIErrorKind`/`ProviderError`/`AIOutputRejected`, the generalized provider-selection helper (`has_usable_provider`, `build_router` — decoupled from review-service's `Settings`), a `ProviderConfigEntry` plain-data shape (provider/model/enabled/priority/api_key) as the boundary type between "wherever config comes from" and the router.

**DOMAIN-SPECIFIC (stay put):** `ReviewGenerator`/`QuestionnaireGenerator` ports and their input/output dataclasses, `prompts.py`, `review_validation.py`, `catalog_content.py`'s questionnaire validation, `generated_reviews`/`questionnaire_generation_attempts` persistence, the Redis generation lock and rate limiting, `/health`'s wiring (pattern reused, code not shared), and (once built) `GMBReviewReplyGenerator`/`GMBPostGenerator` + their own prompts/validation/persistence.

**One correction to the prompt's starting hypothesis:** "provider/model configuration" and "API secrets" were listed as likely-shared infrastructure. On inspection, the *code shape* (model/repository/service/route) is a good shared pattern, but the *data* should **not** be duplicated per service — see §9. And secrets stay **not** shared at all — see §10.

## 6. Architecture Options

| | A: standalone `ai-service` | B: internal Python library (`ai-lib`) | C: fold into `shared-lib` | D: keep in review-service, expose internal API to GMB | E: Hybrid (recommended, = B for the code, keeps config single-owned) |
|---|---|---|---|---|---|
| New deploy unit | Yes — new container, new Nginx upstream, new compose entry | No | No | No | No |
| Extra network hop per generation | Yes (consumer → ai-service → provider) | No (consumer → provider directly) | No | Yes (GMB → review-service → provider) | No |
| DB requirement | Own attempt-log DB, or none | None (library has no DB) | None | None (uses review-service's) | None |
| Auth | New internal-auth surface (mirrors `ADMIN_SERVICE_CREDENTIAL`/peer-credential) | N/A — in-process | N/A | Reuses existing peer-service credential pattern, but GMB is coupled to review-service's uptime for every generation | N/A for generation; peer-credential reused only for the low-frequency config read |
| Latency | Worst — customer/owner wait includes the new hop | Best — same as today | Best | Bad — customer/owner wait now includes review-service's own load/availability | Best |
| Failure isolation | New independent failure mode (ai-service down ⇒ both domains broken even if providers are fine) | Provider outage is the only shared failure mode (same as today) | Same as B | GMB's AI capability now depends on review-service being up | Same as B |
| Scaling | Independently scalable, but no evidence of AI-specific CPU/network bottleneck today to justify it | Scales with each consumer's own process | Same as B | N/A | Same as B |
| Secrets | Centralized in one process — real security upside | Each consuming service still holds its own keys in its own env | Same as B, but now every service that installs shared-lib pulls in `openai`/`google-genai` deps whether it uses AI or not | review-service keeps sole custody of keys | Each consumer holds its own keys, same as B |
| Provider SDK ownership | ai-service only | ai-lib only, imported by consumers | shared-lib (bloats every service's deps) | review-service only | ai-lib only |
| Testing | Needs an internal HTTP mock layer | Pure unit tests with fake adapters (exactly what review-service already does) | Same as B | Needs an internal HTTP mock layer for GMB's tests | Same as B |
| Operational complexity | New CI job, new Dockerfile, new deploy/rollback, new health endpoint, new on-call surface | One new CI job (`ai-lib-tests`, mirrors `shared-lib-tests`), one new line per consumer's `requirements.txt`/Dockerfile | Slight — shared-lib's existing CI job grows | None beyond what exists | Same as B, plus a small cached peer-service read for config |
| Migration effort | Largest | Moderate (extract + re-point imports) | Moderate, but pollutes shared-lib's "no business logic, no heavy deps" identity | Smallest code change, worst long-term coupling | Moderate, same as B |
| Future extensibility | Good once justified by real independent-scaling need | Good — new consumers just add a `requirements.txt` line | Good, but shared-lib becomes a dependency magnet | Poor — every new consumer adds another point of coupling to review-service | Good |

CI has **no Docker build step at all today** (§1) — Option A would require building that entire pipeline from scratch, not just adding one job, which is a materially larger lift than the table's "operational complexity" row alone conveys.

## 7. Recommended Architecture

**Option E (Hybrid), concretely: Option B for all generation code, with the provider-configuration *data* kept single-owned rather than duplicated.**

- A new internal library package `ai-lib/` at the repo root, sibling to `shared-lib`, installed the same way (`-e ../ai-lib` in each consumer's `requirements.txt`, `COPY ai-lib /ai-lib` in each consumer's Dockerfile, one new `ai-lib-tests` CI job mirroring `shared-lib-tests`).
- It ships exactly the SHARED-CANDIDATE layer from §3.12/§5: `ProviderAdapter`/`AdapterResult`, `OpenAIAdapter`/`GeminiAdapter`/`XAIAdapter`, `ProviderRouter`/`ProviderPlan`, `AIErrorKind`/`ProviderError`/`AIOutputRejected`, `ProviderConfigEntry`, and a generalized `build_router(entries) -> ProviderRouter` / `has_usable_provider(entries) -> bool`.
- review-service keeps `ReviewGenerator`/`QuestionnaireGenerator`, `prompts.py`, `review_validation.py`, its persistence, its lock, its rate limiting — unchanged behavior, just importing the router/adapters/errors from `ai-lib` instead of its own `providers/`/`router.py`/`errors.py`.
- GMB, when it builds AI (AI-COMMON-3/4), adds its own `GMBReviewReplyGenerator`/`GMBPostGenerator` following the identical wrapper-around-`ProviderRouter` pattern, its own prompts/validation/persistence, and its own env-var-sourced API keys — importing the same `ai-lib`.
- Provider **configuration** (the enabled/priority/model chain) stays a single source of truth — review-service's existing, already-shipped, already-admin-integrated `ai_provider_configs` table and `/internal/review/ai/providers` API — rather than being duplicated into a second table/migration/admin route per consumer. See §9 for exactly how GMB reads it.

**Why this is best for Sendlo at the current stage:**

1. **It's the only option that matches the platform's own established pattern.** Every other cross-cutting concern (DB session handling, Redis, RabbitMQ, JWT, encryption, response envelope) is a `-e ../shared-lib` library, never a service. `AGENTS.md` §8's own principle — "new provider = new adapter behind a shared contract, never a service-boundary decision" — already describes exactly what `services/ai/` does today. A library is the path of least architectural surprise for whoever maintains this next.
2. **No new network dependency, no new failure mode.** The prompt explicitly worries about provider outages; a library changes nothing about that (the provider is still the single point of failure) while a standalone service *adds* a second one (ai-service itself) for no corresponding benefit at this scale.
3. **CI/deploy cost is proportional to the actual need.** No Docker build pipeline exists in this repo yet (§1) — Option A's "just add a service" is actually "build a service deployment pipeline from scratch, then add a service to it." A library costs one CI job and one `requirements.txt` line per consumer.
4. **It doesn't bloat every other service.** Folding into `shared-lib` (Option C) would force `openai`/`google-genai` SDK dependencies onto all 11 services that already depend on shared-lib, most of which will never touch AI. A sibling package only the AI consumers install avoids this entirely.
5. **Testing stays exactly as strong as it is today.** review-service's 13 AI test files already prove the router/adapter layer with fake adapters, zero real network calls except the opt-in smoke suite — a library extraction changes nothing about that story; a service boundary would force GMB's tests to either hit a real internal HTTP server or build a new mocking layer for no reason.
6. **It doesn't couple GMB's uptime to review-service's uptime for the actual AI-generation hot path** — Option D would. The one place this audit does introduce a cross-service dependency (config chain reads, §9) is deliberately kept low-frequency and cache-backed, not on the per-request hot path.

## 8. In-Process Library vs AI Service — explicit evaluation

| Criterion | A. In-process library | B. Central `ai-service` | Verdict |
|---|---|---|---|
| Latency (Review Collector, customer waits) | No added hop; the existing 45s/15s budget is unchanged | +1 network hop before the provider is even reached, inside an already-tight customer-facing budget | **A** |
| Latency (GMB, owner waits) | No added hop | Same extra hop, less punishing since GMB is not customer-real-time, but still pure overhead | **A** |
| Security | Each service still holds its own provider keys in its own env (same as today) | Real advantage — only one process ever holds provider keys | **B**, but the advantage is marginal today: the repo already has *worse* secret hygiene problems in flight (`secrets/` has real committed credentials — see `AGENTS.md` §12, independent of this audit) that centralizing AI keys would not fix, and the existing per-service `.env` convention already isolates keys reasonably (no shared secrets file exists for *any* concern in this repo, not just AI) |
| Reliability | Zero new network dependency | A new single point of failure shared by every AI consumer, on top of the provider itself | **A** |
| Scaling | Scales with each consumer's own process/replica count; no evidence today of AI work being a distinct CPU/network bottleneck from the rest of review-service's workload | Independently scalable, but solving a problem that hasn't been observed | **A** (no demonstrated need for B's benefit) |
| Deployment | One `requirements.txt` line + one Dockerfile `COPY` line per consumer; one new CI job | A full new service: Dockerfile, compose entry, Nginx upstream (or none, if internal-only), health endpoint, CI matrix entry, deploy/rollback runbook — and this repo's CI has no Docker build step to extend in the first place | **A** |
| Failure isolation | Provider outage affects both domains either way (unavoidable — same external dependency) | Provider outage affects both domains **and** an ai-service outage now also affects both domains, independently | **A** |
| Cost | No control difference either way — a global provider chain with no billing/quotas (as required) doesn't benefit from centralization | Same | **Tie** |
| Testing | Fake-adapter unit tests, exactly the existing review-service pattern | Requires mocking an internal HTTP service, a strictly worse testing story for no benefit | **A** |

**Recommendation: A — in-process library.** Nothing about Sendlo's current scale, team size, or deployment maturity justifies the network hop and new failure/deploy surface of a central service. Revisit only if a future, concrete requirement emerges that a library structurally cannot satisfy (e.g., genuinely independent AI-workload scaling, or a hard security mandate that no domain-service process may ever hold a provider key) — at that point the domain generators, prompts, and persistence do not need to change; only the router/adapter layer would move behind a network call, which is exactly why keeping that layer cleanly isolated in `ai-lib` today (rather than smeared across `review_generation_service.py`) is what makes that future migration cheap if it's ever needed (see §29 Strangler plan).

## 9. Provider Configuration

Requirements confirmed as already met by the existing schema: `provider, model, enabled, priority` (no `is_default`), one global chain, no per-business config, no billing, no quotas — all true today in `review.ai_provider_configs`.

**Decision: keep the config single-owned in review-service, do not duplicate the table per consumer.** Rationale: "one global provider chain" is a single-writer invariant. Duplicating the table+migration+admin-route into every future AI consumer (GMB, and whatever comes after) creates N tables that must be kept identical by fan-out writes from admin-service — a correctness hazard (partial-write divergence) for a config that changes rarely and needs to be *exactly* consistent across services. A single source of truth avoids the hazard entirely.

**Mechanism for GMB (and future consumers) to read the chain:**
- review-service's existing route is generalized with a second, neutral mount point — e.g. `/api/v1/internal/ai/providers` served by the same handler/table as today's `/api/v1/internal/review/ai/providers` (kept for backward compatibility, not removed). This is additive, not a rename of anything review-specific.
- GMB calls this route using the **peer-service credential pattern already documented and in use elsewhere** (`09-security-tenancy.md`: "a plainer peer-service credential for non-admin internal calls, e.g. notification-service reading auth-service's contact-info endpoint") — not the admin-only `ADMIN_SERVICE_CREDENTIAL` path, since this is a service-to-service read, not an admin-initiated one.
- GMB caches the fetched chain in-process with a short TTL (recommend 60s) and a last-known-good fallback on fetch failure, so a transient review-service blip never blocks GMB's ability to generate (bounded staleness, not a hard runtime dependency).
- `admin-service`'s existing `review_service_client.py` proxy is untouched; if/when a Super Admin UI wants to manage the chain from a GMB-branded screen, it still calls the same underlying review-service route.

This keeps `AIProviderConfig`'s model/repository/service *code* generalizable into `ai-lib` (so a future service that legitimately needs its own local chain isn't blocked from having one), while keeping today's actual *data* single-owned.

### 9.1 Addendum (GMB-10D.3) — image configuration ownership

The single-owner decision above is extended, not changed, for IMAGE generation. Review Service remains the one central AI-configuration authority, but image configuration is a SEPARATE table, `review.ai_image_provider_configs` (one row per image-capable provider, unique priority), rather than a capability column on `ai_provider_configs`: the text table is one-row-per-provider with a global unique priority and is read whole by Review's own text router, so sharing it would have required dropping both constraints and filtering every text reader. Admin manages it through `GET|PUT /api/v1/admin/review/ai/image-providers` (existing `review_ai.*` permissions); GMB reads `GET /api/v1/internal/review/ai/image-providers/effective` through a second instance of the same cache class (identical 60 s TTL / 300 s bounded-stale / single-flight / cooldown behaviour), so an image-config outage cannot affect text generation and vice versa. Provider secrets stay service-local. The supported image models live in a pure static catalog in `sendlo_ai.image_catalog` (no provider API discovery), used by Review to validate writes, by the admin UI for its dropdowns, and defensively by GMB before any adapter is built.

## 10. Secret Management

Current state: `REVIEW_OPENAI_API_KEY`, `REVIEW_GEMINI_API_KEY`, `REVIEW_XAI_API_KEY` live only in `review-service/.env` (and `.env.example`), sourced by `core/config.py`, never accepted through any API (the config API explicitly rejects `api_key`/`key`/`secret`/`token` fields), never stored in Postgres.

**Recommendation: do not rename, and do not centralize, secrets in this phase.** Reasons:
- No shared secrets store exists anywhere in this repo for *any* concern — the root `.env.example` is explicitly Compose/Nginx-only by its own header comment; every service's secrets live in that service's own `.env`. Renaming to `SENDLO_AI_OPENAI_API_KEY` etc. would be purely cosmetic today (nothing reads the "common" prefix specially) and would touch deploy configs in two places for zero functional gain.
- `ai-lib` itself must be **naming-agnostic**: it never reads environment variables directly. Each consuming service's own `Settings` class reads its own env vars (whatever it calls them — `REVIEW_OPENAI_API_KEY` for review-service, e.g. `GMB_OPENAI_API_KEY` for gmb-service once it needs one) and passes already-resolved key strings into `ProviderConfigEntry` at construction time. This is a stronger boundary than a shared naming convention — it makes the rename question moot rather than deferring it.
- **Secrets remain outside the database** in every scenario considered — the config table never has an `api_key` column, by construction, today and after this change.
- Revisit a common `SENDLO_AI_*` naming convention only if/when a genuinely shared secrets-management layer (e.g., a vault, or a shared `.env`) is introduced platform-wide — that is a bigger decision than this audit's scope and would apply to all secrets, not just AI's.

## 11. Common AI Contract

Per §13's own instruction not to build a bloated universal prompt schema, this audit does **not** propose a single `AIRequest`/`AIResponse` type that domain generators must conform to. Instead:

- `ReviewGenerationInput`/`Result` and `QuestionnaireGenerationInput`/`Result` **stay exactly as they are** — domain-specific, unchanged, not generalized.
- The one genuinely generic contract that already exists and should move as-is: `AdapterResult` (`text, parsed, model, prompt_tokens, completion_tokens, finish_reason, request_id`) and the `ProviderAdapter.complete(*, model, system, user, max_output_tokens, timeout_seconds, json_schema)` method signature — this **is** the `AIRequest`/`AIResponse` the prompt asks for, already minimal and already proven across three providers and two domains.
- `AIErrorKind`, `ProviderError`, `AIOutputRejected` **are** the `AIError` contract requested — already provider- and domain-neutral, move unchanged.
- `AIUsage` (prompt/completion token counts) and `AIDeadline` (chain/per-provider timeout) are not separate types — they're fields on `AdapterResult` and constructor args on `ProviderRouter`/`ProviderConfigEntry` respectively. Introducing dedicated wrapper types for them would add ceremony without adding capability.
- `AIStructuredOutput` = the existing `json_schema` parameter + `AdapterResult.parsed` — already generic (both OpenAI's strict JSON schema mode and Gemini's `response_json_schema` are normalized behind this one parameter today).

**Conclusion:** the common AI contract this repo needs already exists, almost verbatim, inside `review-service/app/services/ai/providers/base.py` and `errors.py`. This is code motion with light generalization (decoupling `provider_factory.py` from review-service's `Settings`), not new design.

## 12. Review Integration (post-extraction)

`ReviewGenerationService` and `QuestionnaireDraftService` are **unchanged at the call-site level** — they still call `self._generator.generate(inp)` where `self._generator` is a `RouterReviewGenerator`/`RouterQuestionnaireGenerator`. The only change is *inside* those wrapper classes and `factory.py`: they import `ProviderRouter`, `ProviderAdapter` subclasses, `AIErrorKind`, `ProviderConfigEntry` from `ai_lib` instead of local sibling modules, and `provider_factory.py`'s `build_router()` takes an explicit `list[ProviderConfigEntry]` (built from `settings` + the DB config rows, exactly as today) instead of importing `ai-lib` — err, instead of being itself un-generalizable. All of §3.4's exact numbers (45s/15s/40s margin), §3.3's fallback policy, §3.5's error taxonomy, §3.6's caps/validation/locking, and §3.11's test suite are preserved unchanged — this is the explicit non-negotiable of AI-COMMON-2 (see the Implementation Plan).

## 13. GMB Review Reply Integration (conceptual, AI-COMMON-3)

```
GMB owner action (API call)
  → GMBReviewReplyGenerationService (new, gmb-service)
      → Redis lock / rate limiting (new, GMB's own — same pattern as review-gen:{id}, different key)
      → build GMBReplyGenerationInput server-side from GmbReview + GmbBusinessContext
  → GMBReviewReplyGenerator.generate(inp)   — new Protocol, gmb-service-owned
  → RouterGMBReplyGenerator (new, thin wrapper — same shape as RouterReviewGenerator)
  → ai_lib.ProviderRouter.run()             — shared, imported
  → ai_lib provider adapters                — shared, imported
  → OpenAI / Gemini / xAI
```
Input fields (conceptual, per §4.A): original review text, rating, business name, location, niche/category (once modeled), services (once modeled), business context (tone/instructions/forbidden topics/preferred phrases/sign-off), response tone override if the owner supplies one. Output: reply text only. Validation: length, tone, no invented facts, no unsupported claims, no inappropriate content, no keyword stuffing — a new `gmb_reply_validation.py`, same *shape* as `review_validation.py`, GMB-specific grounding corpus (the review text + business context, not a questionnaire's Q&A). No implementation in this audit.

## 14. GMB Post Integration (conceptual, AI-COMMON-4)

Same call-chain shape as §13, with `GMBPostGenerator` producing structured output (`json_schema`, following the questionnaire generator's precedent): post text, CTA, optional title, post type/category, optional offer/event data — fields to be finalized against Google's actual current Business Profile posting API at implementation time, not assumed here per the instruction not to over-design a GMB product in this audit.

## 15. Context Architecture

Confirmed preference holds: **domain services construct their own semantic input; the common AI layer never reads a database.** Today, `ReviewGenerationService._build_input()` and `QuestionnaireDraftService`'s context-merge already do exactly this — `ai-lib`'s `ProviderRouter`/adapters take a fully-resolved `system`/`user` string pair, never a business ID. GMB's future `GMBReviewReplyGenerationService` would follow the identical pattern: build its own input from `GmbReview`+`GmbBusinessContext`, never hand `ai-lib` anything but resolved strings. No generic `BusinessAIContext` type is introduced — it would either be too thin to matter (duplicating what `system`/`user` strings already are) or would tempt a future author into putting DB access inside the shared layer, which this audit explicitly rejects.

## 16. Persistence Boundary

**No common AI database.** Recommendation matches the prompt's own preference for the smallest viable design:
- `ai-lib` persists nothing and has no DB dependency at all.
- review-service keeps `generated_reviews`/`questionnaire_generation_attempts`/`question_set_versions` provenance columns, unchanged.
- GMB gets its own new tables when AI-COMMON-3/4 land (reply-generation attempts, post-generation attempts), each following review-service's proven append-only-attempt-with-`is_current`-pointer shape, in GMB's own schema, via GMB's own additive migrations.
- Provider/model/token usage metadata is captured by whichever domain table already exists for that call (as today) — no separate cross-service "AI usage" table is introduced, since nothing in this audit demonstrates a requirement for cross-service AI usage reporting beyond what each domain already logs and persists.

## 17. Event Boundary

**No new common AI events.** Per the prompt's explicit preference and confirmed by inspection: `shared-lib`'s `EVENT_REGISTRY` already only carries domain events (`review.review_generated`, `review.review_generation_failed`, `review.questionnaire_published`, all content-free). GMB's future reply/post generation would add its own domain events (e.g. `gmb.reply_generated`) following that exact content-free convention, additive to `EVENT_REGISTRY`, in the phase that actually builds the feature — not in AI-COMMON-1/2.

## 18. Observability

Required fields (provider, model, duration, success/failure, fallback used, token usage, correlation ID) are **already emitted by the caller today** via `shared-lib`'s structured JSON logging, not by a generic AI layer. Recommendation: keep it that way — `ai-lib`'s `ProviderRouter` can optionally accept a lightweight callback/hook so callers get a consistent field-naming convention (`provider, model, duration_ms, success, fallback_used, error_kind, request_id`) without `ai-lib` owning a logging dependency or a centralized log sink. **Never logged, in either the current code or the recommended design**: prompts, customer/review text, review content, private feedback, API keys — confirmed already true of review-service's logging (asserted by tests, e.g. the smoke suite's "no API key or raw customer text ever appears in captured logs" assertion) and required to remain true of any GMB addition.

## 19. Rate / Cost Controls

**No billing, no elaborate quota system — confirmed as required and matching current practice.** review-service's caps (`REVIEW_AI_MAX_GENERATIONS_PER_SESSION=3`, `..._MAX_ATTEMPTS_PER_SESSION=10`, plus Redis-backed per-IP/per-session rate limits) are **domain-specific** (a "session" is a Review Collector concept) and correctly live in `review_generation_service.py`, not in `services/ai/`. `ai-lib` should not centralize rate limiting — GMB's needs will differ (e.g., "per location per day" rather than "per session"), and forcing one shape onto both would either underfit one domain or reintroduce domain concepts into the shared layer. The **smallest common protection** worth adding centrally: `ai-lib`'s `ProviderRouter` already refuses to proceed past its deadline (§3.4) and already stops immediately on terminal errors — this bounds worst-case provider call volume per generation request regardless of caller. That, plus each domain's own Redis-backed caps, is suffient; no global cross-service budget is introduced.

## 20. Timeout Architecture

The 45s chain / 15s provider budget becomes `ai-lib`'s **default**, exposed as constructor parameters on `ProviderRouter` (not hardcoded), so review-service's existing behavior is reproduced by passing the same numbers it uses today, while GMB (or any future consumer) can pass its own values if a use case genuinely needs a different budget (e.g., GMB post generation, per §4.B, is not time-critical and could reasonably use a longer or shorter budget without requiring any change to `ai-lib` itself). No provider-specific timeout complexity is introduced — the per-provider budget is provider-agnostic today (`15.0` applies identically to OpenAI/Gemini/xAI) and should stay that way.

## 21. Health

Principle confirmed and preserved: **health never calls a paid provider API.** `ai-lib` ships the generalized `has_usable_provider(entries: list[ProviderConfigEntry]) -> bool` helper (config-presence check only, no network call) that `_ai_generation_ready()`-shaped functions in each service call against their own resolved config. No active provider probe is added anywhere. Each service still composes its own `/health` dependency dict (`database`, `redis`, `outbox_publishing`, `ai_generation`, ...) — `ai-lib` does not own a `/health` endpoint or a health-aggregation mechanism of its own.

## 22. Security / Privacy

Cross-service data-leaving-Sendlo inventory:

| Service | Data reaching the provider | Existing protection |
|---|---|---|
| Review Collector | customer-written words, questionnaire answers, business context, service/niche/location names | redacted `input_snapshot` (structure/counts only, no verbatim text), content-free events, no prompt/text logging (test-asserted) |
| GMB (future) | Google review text (third-party — the reviewer's own words, not Sendlo's or the business's), business context, location info, post content/context the owner supplies | not yet built — this audit requires the same redaction/no-logging discipline be carried over verbatim, plus an explicit note that Google review text is *third-party* content, which the business owner should be made aware is sent to an AI provider (a consent/ToS concern outside this audit's scope) |

Trust boundary: Sendlo's own services are trusted; the three AI providers (OpenAI, Gemini, xAI) are external and their retention/training policies are **outside Sendlo's control** — this audit makes no legal claim about what those providers do with submitted data beyond what's contractually documented by each provider; `REVIEW_AI_PROVIDER_ZERO_RETENTION` in review-service today is explicitly an *ops assertion the app cannot enforce*, and this stays true after any extraction. Redaction/retention practices for GMB must mirror review-service's (never log prompts or provider-bound text, redact persisted snapshots, no PII beyond what's already collected for the sync feature).

## 23. Provider Capability Matrix

| Capability | OpenAI | Gemini | xAI |
|---|---|---|---|
| Plain text generation | Yes (`chat.completions.create`) | Yes (`generate_content`) | Yes (OpenAI-compatible endpoint, same SDK shape as OpenAI) |
| Structured output / JSON schema | Yes (strict `response_format`) | Yes (`response_json_schema`) | Yes (inherits OpenAI's `response_format`, since `XAIAdapter` subclasses `OpenAIAdapter`) |
| Token usage reporting | Yes | Yes | Yes (via the OpenAI-compatible response shape) |
| Safety/refusal signaling | Yes (`finish_reason` incl. content filter) | Yes (safety finish reasons) | Yes (same path as OpenAI) |
| SDK retry behavior | Explicitly disabled (`max_retries=0`) — `ai-lib` owns retry/fallback timing exclusively | Explicitly disabled (`HttpRetryOptions(attempts=1)`) | Inherits OpenAI's disabled-retry config |
| Model selection | Per `ai_provider_configs.model` | Same | Same |

`AdapterResult.finish_reason` already normalizes all three into one small enum (`stop|length|content_filter|other`) — this is the abstraction boundary, and it already accommodates the providers' real differences (per the instruction not to force artificial identical capabilities) without leaking any provider-specific type into a domain service.

## 24. Failure / Fallback Matrix

Preserved unchanged from review-service's already-tested behavior (no adjustment demonstrated as necessary by this audit):

| Condition | Retry same provider | Fallback to next | Terminal | Notes |
|---|---|---|---|---|
| Timeout | No | Yes | — | `AIErrorKind.TIMEOUT` |
| Network error | No | Yes | — | `CONNECTION_ERROR` |
| 429 | No | Yes | — | `RATE_LIMITED` |
| 5xx | No | Yes | — | `SERVER_ERROR` |
| Provider unavailable | No | Yes | — | `PROVIDER_UNAVAILABLE` |
| Unsupported model | No | Yes (skip, never retried) | — | `MODEL_UNAVAILABLE` |
| Auth/config failure | No | Yes (skip, never retried) | — | `AUTHENTICATION_ERROR` / `CONFIGURATION_ERROR` |
| Malformed output | No | Yes — **exactly one** more provider | Yes, after the one allowance is spent | `MALFORMED_OUTPUT` |
| Domain validation failure | No | Yes — shares the one-fallback allowance with malformed output | Yes, after the allowance is spent | `VALIDATION_ERROR`, raised via `AIOutputRejected` |
| Safety refusal | No | **No** | **Yes, immediately** | `SAFETY_REFUSAL` |
| Invalid request | No | **No** | **Yes, immediately** | `INVALID_REQUEST` |
| No provider configured | N/A | N/A | Yes, immediately | `NO_PROVIDER` |
| Internal application error (non-`ProviderError`) | No | — | Mapped via `_classify_provider_error()`'s string-matching catch-all today | Candidate cleanup: this ad-hoc classifier could move into `ai-lib` as a proper catch-all mapping to `AIErrorKind.UNKNOWN`, tracked as an Open Decision (§ Open Decisions), not required for AI-COMMON-1/2 |

## 25. Test Architecture

- **`ai-lib` tests** (new, moved+generalized from review-service's existing files): adapter tests (fake SDK objects, per provider), router tests (every row of §24's matrix), timeout/deadline tests, structured-output tests, secret-protection tests (no key ever appears in a log/response). These are near-verbatim ports of `test_ai_provider_adapters.py`, `test_ai_router.py`, `test_ai_provider_factory.py` — review-service's existing suite already *is* this test architecture; AI-COMMON-1 moves the tests with the code.
- **review-service tests**: `test_review_generation_service.py`, `test_questionnaire_draft_service.py`, `test_review_validation.py`, `test_ai_health.py`, `test_ai_provider_config_api.py`, `test_template_generator.py`, `test_real_provider_smoke.py` — stay in review-service, now importing `ai_lib` where they currently import local `services/ai/*` modules; must stay 100% green, unchanged assertions, through AI-COMMON-1/2 (this is the primary regression gate).
- **GMB tests** (new, AI-COMMON-3/4): reply generation service tests, post generation service tests, domain validation tests, Google-specific rule tests — same layered shape as review-service's, built fresh since GMB starts from zero.

## 26. Deployment Architecture

| | A. Library in each service | B. Standalone service |
|---|---|---|
| Docker | +1 `COPY ai-lib /ai-lib` line per consumer's Dockerfile (mirrors the existing `COPY shared-lib /shared-lib` line) | New Dockerfile, new image, new registry entry |
| Secrets | Unchanged — each service's own `.env` | New service needs every provider key that any consumer needs |
| Scaling | Scales with each consumer | Independent scaling, unused today |
| Networking | None — in-process | New Nginx upstream or internal-only DNS entry, new service-to-service auth |
| Health | Each consumer's existing `/health` gains a helper call | New dedicated health endpoint |
| CI | +1 job (`ai-lib-tests`), mirrors `shared-lib-tests` exactly | New matrix entry, and — since this repo's CI has no Docker build step at all today — the first Docker build step in this repo's CI would need to be built for this service specifically |
| Deployment | No new deploy unit | New deploy unit, new rollback runbook |
| Rollback | Revert the two consumers' `requirements.txt`/imports | Revert a service version, plus whatever depended on it in the interim |
| Latency | None added | +1 hop |

**Recommendation for the current stage: A.** It can evolve into B later without redesigning the domain layer (see §29 Strangler plan) — the entire point of keeping `ai-lib`'s router/adapter code cleanly separated from domain generators is that if a hard requirement for B ever appears, only the boundary where `RouterReviewGenerator`/`RouterGMBReplyGenerator` call `ai_lib.ProviderRouter` needs to become an HTTP call instead of a function call; the ports, prompts, validation, and persistence in each domain service do not change at all.

## 27. Migration Strategy

No destructive migration anywhere in this plan.

- `ai_provider_configs`, `questionnaire_generation_attempts`, `generated_reviews`: **no migration** — these stay exactly where they are, in review-service's schema, untouched by AI-COMMON-1/2 (pure code motion, zero schema change).
- GMB's future reply/post attempt tables: **new, additive** migrations in AI-COMMON-3/4, GMB's own schema.
- No shared-lib migration, no new shared migration path — `ai-lib` has no DB of its own.

## 28. Backward Compatibility

Review Collector's public customer endpoints, session state machine, generated-review semantics, questionnaire publishing, handoff, analytics, and retention are **untouched by every phase in this plan** — AI-COMMON-1/2 is a pure internal refactor of `services/ai/` with the explicit acceptance criterion (see Implementation Plan) that the full existing review-service test suite (well over 200 tests, per `docs/REVIEW_COLLECTOR_RC0_AUDIT.md`'s running counts) passes unchanged, and the OpenAPI surface is byte-identical before/after. GMB's existing OAuth/discovery/review-sync behavior (Phase 0C/1/2, per its own commit history) is untouched by AI-COMMON-1/2 entirely (GMB isn't even a consumer yet) and only gains new, additive endpoints/tables in AI-COMMON-3/4 — nothing existing in GMB changes shape.

## 29. Strangler Migration Plan

Designed for the actual repository (not the prompt's generic example), sequenced so review-service is never broken mid-flight:

1. **AI-COMMON-1**: create `ai-lib/` containing verbatim-behavior copies of `providers/base.py`, `openai_adapter.py`, `gemini_adapter.py` (incl. xAI), `router.py`, `errors.py`, plus a *new*, thin, Settings-decoupled `provider_factory.py` (`ProviderConfigEntry`, `has_usable_provider`, `build_router`). review-service is **not yet repointed** — `ai-lib` exists and has its own green test suite, but nothing imports it yet. Zero behavior change possible by construction (nothing consumes it).
2. **AI-COMMON-2**: review-service's `factory.py`/`router_generators.py`/`ai_provider_config_service.py` import from `ai_lib` instead of local sibling modules; the old `services/ai/{providers,router.py,errors.py,provider_factory.py}` are deleted (no dead duplicate code left behind). Full existing test suite must stay green with zero assertion changes beyond import paths. This is the moment behavior-preservation is actually proven.
3. **AI-COMMON-3**: GMB adds its own `GMBReviewReplyGenerator` + wrapper + prompts + validation + persistence + Redis lock/rate limit, importing `ai_lib` directly (GMB was never coupled to review-service's old code, so there's no "remove the old GMB copy" step — it never existed).
4. **AI-COMMON-4**: GMB adds `GMBPostGenerator`, same shape.
5. **AI-COMMON-5**: provider-config chain becomes readable by GMB via the neutral internal route + peer-service credential + cache (§9) — only needed once GMB actually wants real (non-template) providers, so this can be pulled earlier if AI-COMMON-3 needs real providers sooner than expected, or deferred if GMB ships template-mode first exactly as review-service originally did in RC-1.
6. **AI-COMMON-6/7**: cross-service security/performance verification, then production verification — no code change, verification only.

No step requires taking review-service's AI capability offline; `ai-lib`'s introduction (step 1) and review-service's repoint (step 2) are two separate, independently revertable commits/PRs.

## 30. Implementation Phases

Full per-phase detail (objective, exact scope, files, migration, API/event/deployment impact, dependencies, tests, acceptance criteria, rollback, forbidden scope) is in **`docs/AI_COMMON_IMPLEMENTATION_PLAN.md`**. Summary:

| Phase | Objective |
|---|---|
| AI-COMMON-0 | This audit + architecture lock (delivered by this document set) |
| AI-COMMON-1 | Extract `ai-lib` — provider adapters, router, error taxonomy, generalized config-selection helpers. No consumer repointed yet. |
| AI-COMMON-2 | review-service migrates onto `ai-lib`; old duplicate code deleted; full regression proof. |
| AI-COMMON-3 | GMB review-reply AI: generator, prompts, validation, persistence, Redis lock/rate limit, own provider keys. |
| AI-COMMON-4 | GMB post AI: generator, prompts, validation, persistence. |
| AI-COMMON-5 | Provider-config chain made readable by GMB (neutral route + peer credential + cache); admin/Super-Admin wiring extended if needed. |
| AI-COMMON-6 | Cross-service security/performance testing. |
| AI-COMMON-7 | Production verification. |

## 31. Phase Prompts

Ready-to-paste prompts for AI-COMMON-1 through AI-COMMON-7 are in **`docs/AI_COMMON_PHASE_PROMPTS.md`**, following the same inspect-first/exact-scope/prohibited-scope/STOP discipline as `docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md`.

## 32. Risks

1. **`provider_factory.py` generalization subtly changes behavior.** Decoupling `api_key_for`/`build_router` from review-service's `Settings` object is the one piece of AI-COMMON-1 that isn't pure copy-paste. Mitigation: the new `ai-lib` function must be proven equivalent by a test that constructs the exact same `ProviderConfigEntry` list review-service's `Settings`-based path would have produced and asserts an identical resulting `ProviderRouter` plan order.
2. **Deleting review-service's old `services/ai/{providers,router.py,errors.py}` in AI-COMMON-2 before every caller is repointed** would break review-service. Mitigation: the plan's own sequencing (repoint imports, run full suite green, only then delete) plus a single PR/commit boundary makes partial states impossible to ship.
3. **GMB's peer-service read of review-service's provider config (AI-COMMON-5) becomes a hidden runtime dependency if the cache/fallback isn't implemented correctly.** Mitigation: explicit acceptance criterion requiring a test that kills the peer connection and asserts GMB still generates using its last cached chain.
4. **Google Business Profile posting API fields (AI-COMMON-4) may not match whatever is assumed at implementation time** — Google's API surface can change. Mitigation: AI-COMMON-4's prompt explicitly requires verifying the current API before finalizing the output schema, not trusting this audit's placeholder field list.
5. **Secret sprawl if GMB's own provider keys are added carelessly** (e.g., accidentally committed, or reusing review-service's keys across services in a way that makes cost attribution impossible). Mitigation: GMB gets its own distinctly-named env vars from day one (AI-COMMON-3), never reuses `REVIEW_*` vars.
6. **Pre-existing repo hygiene issues are adjacent to this work but out of scope**: the committed `secrets/` credentials and the disabled `.gitignore` patterns (`AGENTS.md` §12) are real and should be fixed independently — this audit does not touch them, per the audit-only constraint, but flags them since any "should we centralize secrets" conversation should not treat this repo's current secret-handling as a model to copy uncritically.

## 33. Open Decisions

- **D1**: Should `_classify_provider_error()`'s ad-hoc string-matching catch-all (review-service, non-`ProviderError` exceptions) become a proper `ai-lib` mapping to `AIErrorKind.UNKNOWN`? Low-risk cleanup, not required for AI-COMMON-1/2 correctness — defer to AI-COMMON-2's implementer to decide, document either way.
- **D2**: Exact cache TTL for GMB's provider-config read (this audit suggests 60s as a reasonable default, not a hard requirement) — finalize during AI-COMMON-5 based on how often the chain is actually expected to change (admin-driven, infrequent).
- **D3**: Whether GMB's reply/post attempt tables should be named to visually mirror review-service's (`gmb_reply_generation_attempts`, `gmb_post_generation_attempts`) or use GMB's existing naming conventions (`gmb_*` prefix already used throughout GMB's schema) — recommend the latter for consistency with GMB's existing tables, decide at AI-COMMON-3 implementation time.
- **D4**: Whether/when to revisit the `SENDLO_AI_*` secret-naming question (§10) — explicitly deferred, not decided, pending a platform-wide (not AI-specific) secrets-management decision.

## 34. Final Recommendation

**COMMON AI ARCHITECTURE: APPROVED RECOMMENDATION — Option E (Hybrid): new in-process library `ai-lib/`, provider configuration single-owned by review-service and read cross-service via a cached peer-service call, no standalone `ai-service`.**

1. **New `ai-service`?** No.
2. **Shared library?** Yes — `ai-lib/`, sibling to `shared-lib`, same editable-install convention.
3. **Hybrid?** Yes, in the specific sense of §7/§9: library for all generation code, single-owned data for provider configuration.
4. **Where do provider adapters live?** `ai-lib` (`OpenAIAdapter`, `GeminiAdapter`, `XAIAdapter`).
5. **Where does `ProviderRouter` live?** `ai-lib`.
6. **Where does provider configuration live?** review-service's existing `ai_provider_configs` table/API (single source of truth); GMB reads it via a cached peer-service call, does not duplicate it.
7. **Where do secrets live?** Each consuming service's own `.env` (`REVIEW_*` today, GMB gets its own distinctly-named vars when it needs them) — never in the DB, never renamed to a common prefix in this phase.
8. **Where do domain prompts live?** In each domain service (`review-service/app/services/ai/prompts.py` unchanged; GMB gets its own new `prompts.py` in AI-COMMON-3/4).
9. **Where does domain validation live?** In each domain service (`review_validation.py` unchanged; GMB gets its own new validation module).
10. **Where does domain persistence live?** In each domain service's own schema (`generated_reviews`/`questionnaire_generation_attempts` stay in review-service; GMB's new attempt tables go in GMB's own schema).
11. **How does Review use it?** Exactly as today, functionally — `ReviewGenerationService`/`QuestionnaireDraftService` call unchanged wrapper classes that now import `ai-lib` instead of local sibling modules.
12. **How does GMB use it?** New `GMBReviewReplyGenerator`/`GMBPostGenerator` (AI-COMMON-3/4), following review-service's exact wrapper-around-`ProviderRouter` pattern, importing `ai-lib` directly from day one (no legacy code to migrate away from).
13. **What happens to current review-service AI code?** The provider-neutral layer (`providers/`, `router.py`, `errors.py`, `provider_factory.py`) moves to `ai-lib` and is deleted from review-service once repointed (AI-COMMON-1/2). The domain-specific layer (`port.py`, `input.py`, `questionnaire_port.py`, `questionnaire_input.py`, `prompts.py`, `review_validation.py`, `router_generators.py`, and all persistence/lock/rate-limit code) stays in review-service, unchanged in behavior.
14. **Migration sequence?** §29 (create `ai-lib` unconsumed → repoint review-service + delete old code → GMB reply → GMB post → config-chain cross-service read → cross-service verification → production verification).
15. **Required migrations?** None for AI-COMMON-1/2. New additive GMB migrations in AI-COMMON-3/4 only.
16. **Required deployment changes?** One new CI job (`ai-lib-tests`); one `requirements.txt` line + one Dockerfile `COPY` line per consumer. No new service, no new Nginx upstream, no compose change beyond what GMB's own new env vars require in its existing `.env`.
17. **Required tests?** `ai-lib`'s own moved+generalized adapter/router/factory tests (AI-COMMON-1); review-service's full existing suite green with import-path-only diffs (AI-COMMON-2, the primary regression gate); new GMB reply/post test suites built from scratch (AI-COMMON-3/4); cross-service cache/fallback test (AI-COMMON-5).
18. **Biggest risks?** `provider_factory.py`'s Settings-decoupling subtly changing provider-selection behavior (§32.1); a botched deletion window in AI-COMMON-2 (§32.2); GMB's config-cache fallback not actually protecting against review-service downtime if implemented incorrectly (§32.3).

---

**COMMON AI AUDIT COMPLETE. IMPLEMENTATION NOT STARTED. AWAITING APPROVAL.**
