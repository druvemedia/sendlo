# Review Collector — Phase RC-0 Backend Audit & Architecture Proposal

**Status:** RC-0 audit complete + **RC-1, RC-2, RC-2 AI, RC-3, RC-4, RC-5, RC-6, RC-7, RC-8, and RC-9 implemented** (RC-9: 2026-09-04). See the "as built" sections below.
**Date:** 2026-09-03
**Method:** direct code inspection of the repo as it stands on `main` (commit `6a03f15`), cross-checked against `docs/architecture/00-current-state.md` and the ADRs.

### RC-1 as built (deltas from this plan)

- **New service `review-service`**, schema `review`. Dev host port is **8026**, not 8023 — 8023/8024 are already reserved by `docker-compose.ci.yml` for usage/notification and whatsapp took 8025 (`docker-compose.override.yml`). Port only matters for the dev override file; internally every service is `:8000`.
- **Tables:** `businesses`, `business_context_versions` (keyed `(business_id, source, version)` + a partial-unique `is_active` pointer per source), `locations`, `campaigns`, `review_sessions`, `review_outbox`. Deferred to RC-2/RC-3: `session_answers`, `private_feedback`, `generated_reviews`, and the full niche/service/questionnaire tables.
- **Events:** `review.page_viewed`, `review.session_started`, `review.rating_selected` added to `shared-lib` `EVENT_REGISTRY` (additive), published via the `review_outbox` table + a `review-event-publisher` worker.
- **Surfaces:** console `/api/v1/review/*` (creator JWT) incl. `GET .../campaigns/{id}/qr` (PNG/SVG rendered in-process, no storage); public `/api/v1/r/{public_token}`, `/session`, `/rating` (no JWT, per-IP rate limits); internal `PUT /api/v1/internal/review/businesses/{id}/context` (`ADMIN_SERVICE_CREDENTIAL`, no Nginx location).
- **Nginx:** `upstream review_service` + `/api/v1/review` (+ health/docs) on the catch-all vhost; a **new `server_name sendlo.one` vhost** serving `/api/v1/r`. The bare `/r/{token}` short link is left for the (not-in-repo) customer frontend.
- **AI:** `app/services/ai/` ships the `ReviewGenerator` port + plain-dataclass IO + a `factory.py` that raises `NotImplementedError`. `providers/` is empty. Nothing outside that package imports a provider.
- **CI:** `review-service` added to the `.github/workflows/ci.yml` matrix. **`whatsapp-service` was *not* added** after all — its ~300-test suite could not be confirmed green in a CI-equivalent run here without disrupting the running local stack; recommend adding it in a separate, isolated change.
- **Tests:** 29 review-service tests + 5 `shared-lib` registry tests, green against real Postgres/Redis (state machine incl. contradictory-re-rating 409, expired-session 410, inactive-campaign 410, ownership isolation, context versioning/provenance, outbox publish + retry + poison-row handling, IP rate limiting, internal-route credential gate).

### RC-2 as built (questionnaire engine)

- **Data-driven catalog** in schema `review` (migration `c8e2f0a15d47`, additive): `niches` → `services` → `question_sets` → **immutable `question_set_versions`** (exactly one `PUBLISHED` per set, partial-unique index) → `questions` (`SINGLE_SELECT`/`MULTI_SELECT`/`TEXT`) → `answer_options`. Per-business: `businesses.niche_id` (nullable FK; the RC-1 `niche` string stays) + `business_services` adopt list. Per-session: `session_selected_services` (pins `question_set_version_id`) + `session_answers` (`unique(session_id, question_id)` → resubmit is an upsert). `review_sessions.questionnaire_completed_at` added. **No `if niche == …` branch anywhere** — a test proves Haircut/Hair Colour/Nails yield different question sets purely from data.
- **State machine** extended on the GOOGLE (4-5★) branch only: `RATED → SERVICE_SELECTED → ANSWERING → QUESTIONNAIRE_COMPLETED` (three new `session_state_enum` values). PRIVATE (1-3★) branch unchanged — every RC-2 endpoint 409s for it. Re-selecting services is blocked once `ANSWERING`; `complete` is idempotent; every required question must have a valid answer to complete.
- **Public API** (`/api/v1/r/{public_token}/…`, no JWT, shared `questionnaire_rate_limit` per IP, `public_token`-in-path / `session_token`-in-body — RC-1 convention, **not** the prompt's `/session/{session_token}/…` sub-paths): `GET /services`, `POST /services`, `GET /questionnaire`, `POST /answers`, `POST /questionnaire/complete`. Every question/service/option id is validated against the session's own pinned versions — nothing client-supplied is trusted.
- **Console** (`/api/v1/review/businesses/{id}/services`, creator JWT): `GET` catalog-for-niche + enabled flags, `PUT` the adopt list. `BusinessCreate/Update` gained optional `niche_id` (validated against the catalog).
- **Internal** (`PUT /api/v1/internal/review/catalog`, `ADMIN_SERVICE_CREDENTIAL`, no Nginx location): one bulk niche→services→question-set upsert that publishes a fresh immutable version (archiving the prior one). Chosen over a dozen sub-resource routes.
- **Events** (additive to `EVENT_REGISTRY`): `review.service_selected`, `review.question_answered` (question id/version/kind only — never answer content), `review.questionnaire_completed`. Published through the existing `review_outbox` + `review-event-publisher` worker — **no new worker, no infra change** (no compose/nginx/CI edits in RC-2).
- **Seed**: `python -m app.scripts.seed_questionnaire` (idempotent; `payment-service/seed_plans.py` pattern) seeds Beauty Salon + Haircut/Hair Colour/Nails.
- **AI / Google / private-feedback boundaries**: untouched. `app/services/ai/` still a port + `NotImplementedError` factory; zero Google code; no `private_feedback` table (RC-3).
- **Tests**: 31 new review-service tests (total **60**, all green) + `shared-lib` registry test extended to 6 `review.*` events (`shared-lib` **201** green). Covers the dynamic-questionnaire proof, full select→answer→complete flow + events, version pinning under a catalog change, all state-machine guards, answer-type/option/cross-service/length validation, adopt-list ownership + niche-required, internal-catalog credential gate, public-routes-need-no-JWT.
- **Migration roundtrip** `base→head→base→head` verified clean (twice). **Deviation:** the `session_state_enum` downgrade refuses (with an actionable `RAISE EXCEPTION`) if any `review_sessions` row already holds an RC-2 state — Postgres can't drop enum values, and silently rewriting live sessions would be worse. This matches Open Decision D. Roundtrip therefore requires a DB with no RC-2 session data (true on a fresh CI database; CI never runs `downgrade`).

### RC-2 AI as built (questionnaire draft generation)

The AI sits **above** the deterministic RC-2 engine, at configuration time only. It drafts questions a human publishes; the customer runtime (`list_services` / `get_questionnaire` / `submit_answers` / `complete`) is unchanged and **never calls a generator** (asserted by a test with a call-counter over the full public flow).

- **Migration `d3f9a1c05e82`** (revises `c8e2f0a15d47`, additive): `question_sets.business_id` nullable FK — `NULL` = the global catalog template, non-`NULL` = a per-`(business, service)` override resolved *ahead of* the global one for that business's sessions (old `UNIQUE(service_id)` → two partial unique indexes). `question_set_versions` gains `generated_by` (`MANUAL`|`AI`, enum `question_set_generated_by_enum`, server-default `MANUAL`) + provenance columns: `generation_provider`, `generation_model`, `generation_input_hash` (sha256), `generation_input_snapshot` (JSONB — the provider-neutral input; business config, no PII/secrets), `generation_prompt_tokens`/`generation_completion_tokens`, `generated_by_user_id`/`generated_by_admin_id`, `source_version_id` (what was live for this scope at generation time), `generated_at`. Downgrade drops all of it and refuses (actionable RAISE) if per-business overrides exist. `base→head→base→head` verified clean.
- **AI boundary** (`app/services/ai/`, unchanged discipline): `questionnaire_port.QuestionnaireGenerator` + `questionnaire_input` frozen dataclasses (`QuestionnaireGenerationInput` / `GeneratedQuestion` / `GeneratedOption` / `QuestionnaireGenerationResult`). `factory.get_questionnaire_generator()` dispatches on `REVIEW_QUESTIONNAIRE_AI_PROVIDER` (`template` default, `none` disables). **`providers/template_generator.py`** is a deterministic *structural* generator — it interpolates the input fields (service name → prompts; `emphasize` → options; always a "in your own words" TEXT question), so a Haircut draft differs from a Hair Colour draft with **zero niche/service branching**. `provider` is reported as `"template"` while `generated_by` on the version is `AI` — recorded separately so "AI-authored" and "which engine" never conflate. **A real LLM provider (SDK + credentials + approval) is still pending**; no SDK dependency or key was added.
- **Shared validation** (`app/services/catalog_content.py`): `validate_and_normalize_questions` + `persist_questions`, used by **both** the admin bulk-upsert (`CatalogService`) and the AI draft path — so AI output faces the identical domain rules (kind, counts, prompt/label length, dup options/prompts, TEXT-no-options, SELECT-needs-options). Validation runs **before any write**; an invalid generation persists nothing.
- **`QuestionnaireDraftService`** — `generate` (→ effective context merge, generator call under `asyncio.wait_for` timeout, validate, persist a **DRAFT** version + metadata; never touches the live PUBLISHED version), `list` / `get`, `publish_draft` (archives the prior PUBLISHED of that set, flips DRAFT→PUBLISHED, emits `review.questionnaire_published`), `discard_draft` (→ ARCHIVED). Timeout / provider error → `ExternalServiceException`, nothing persisted.
- **APIs** — console `POST/GET/GET{id}/POST{id}/publish|discard` under `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts` (creator JWT, `user_id`-scoped; publishing creates a **business-scoped** version and can never reach the global set); internal equivalents under `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts` (`ADMIN_SERVICE_CREDENTIAL`, no Nginx location; operates on the global template from a supplied niche-level context). Server limits: one service per generate, `max_questions` cap, context truncated to `context_max_chars`, request timeout.
- **Events**: `review.questionnaire_published` added to `EVENT_REGISTRY` (config-time; `business_id` nullable, `generated_by` MANUAL|AI, no question text). Emitted from the draft-publish path **and** retrofitted into the manual `upsert_catalog` (outbox wired into `CatalogService`) — Open Decision D. Via the existing outbox + `review-event-publisher`.
- **Config** (+ `.env.example`): `REVIEW_QUESTIONNAIRE_AI_PROVIDER=template`, `_MAX_QUESTIONS=12`, `_TIMEOUT_SECONDS=30`, `_CONTEXT_MAX_CHARS=8000`.
- **Runtime resolution**: `QuestionnaireService.select_services` now pins the business's own published override when present, else the global template — the pinned version id still drives everything, so version pinning is unchanged (a test publishes a business draft mid-session and the in-progress session keeps its pinned questions).
- **Selectable ⇒ published questionnaire (migration `e5b2c8d10f47`, revises `d3f9a1c05e82`)**: the public service-selection contract is tightened — a service is selectable **only if** a `PUBLISHED` questionnaire version resolves for it (business override, else global template). `GET /r/{token}/services` hides any service without one; `POST /r/{token}/services` rejects direct selection of one (the uniform "not available" 404); and `session_selected_services.question_set_version_id` is now **`NOT NULL`** (schema-level backstop). This reverses RC-2's earlier "a service with no questionnaire is still selectable, pin may be NULL" allowance. Downgrade drops the `NOT NULL`; roundtrip verified clean.
- **Tests**: **20 new** review-service tests (total **81**, all green) + `shared-lib` registry test extended to 7 `review.*` events (`shared-lib` **203** green). Covers: DRAFT status + full AI metadata/snapshot/hash persisted, live PUBLISHED untouched; Haircut ≠ Hair Colour ≠ Nails drafts with no branching; per-business publish + resolution precedence (this business gets its override, another still gets global); owner cannot reach another business's or the global draft (404); admin global generate + publish (archives prior); discard; **5 malformed-output shapes** rejected with nothing persisted; provider failure + timeout → `ExternalServiceException`, nothing persisted; publish-twice → 409; effective-context merge (super-admin key wins); version pinning survives a mid-session publish; **the generator is invoked 0 times across the whole public flow**; console needs JWT / internal needs the credential; the manual bulk-upsert emits `review.questionnaire_published` (`generated_by=MANUAL`).

### RC-3 as built (private feedback + review collection)

The customer-facing completion layer — the two terminal steps of the **same** server-owned state machine (no second machine). No AI, no Google, no copy/redirect (all RC-4+). Approved decisions RC3-A…F applied as-is.

- **Migration `a9c3f5e21b64`** (revises `e5b2c8d10f47`, additive): two terminal `session_state_enum` values `PRIVATE_FEEDBACK_SUBMITTED` + `REVIEW_COLLECTED` (via `ALTER TYPE … ADD VALUE IF NOT EXISTS`, not *used* in the same tx — RC-2 lesson), and two tables in schema `review`, each with a `unique(session_id)` backstop and all-same-schema FKs (`ondelete CASCADE`, no cross-schema FK):
  - **`private_feedback`** — `session_id`, snapshot `campaign_id`/`location_id`/`business_id`/`rating`, `feedback_text`, `feedback_char_count`, `submitted_at`.
  - **`review_collections`** — same shape with `customer_words`/`customer_words_char_count`. **No** `generated_text`/`edited_text`/provider/model/token/Google-state/AI-status columns — RC-4's generated text lands in a separate table. Selected services + answers are **not** duplicated here — they stay on the RC-2 version-pinned `session_selected_services`/`session_answers`.
  - Downgrade drops both tables and rebuilds `session_state_enum` back to the post-RC-2 value set; it **refuses (actionable `RAISE`)** if any `review_sessions` row already holds an RC-3 state (Open Decision D pattern). `base→head→base→head` verified clean on a DB with no RC-3 session data (CI never runs `downgrade`).
- **State machine** — two new transitions, `completed_at` set on both:
  - `RATED` (route `PRIVATE`, rating 1-3) `--submit feedback-->` `PRIVATE_FEEDBACK_SUBMITTED`
  - `QUESTIONNAIRE_COMPLETED` (route `GOOGLE`, rating 4-5) `--submit words-->` `REVIEW_COLLECTED`
  - `COMPLETED`/`ABANDONED` remain unused enum values — RC-5 (handoff) added no session state, and **RC-7 (retention) deliberately did not add one either** (redaction keeps every row; `sessions_abandoned` stays a live RC-6 derivation).
- **Public API** (`/api/v1/r/{public_token}/…`, no JWT, dedicated `completion_rate_limit` per-IP scope `review-completion`, `public_token`-in-path / `session_token`-in-body):
  - `POST /feedback` — body `{session_token, text}` → `{state, already_submitted, submitted_at}`. 409 for the GOOGLE route or any non-`RATED` state; **no Google URL** in the response.
  - `POST /words` — body `{session_token, text}` → `{state, already_collected, google_review_url, submitted_at}`. 409 for the PRIVATE route or any pre-`QUESTIONNAIRE_COMPLETED` state. The client supplies **only** `session_token` + `text`; rating, route, business/location/campaign ids, selected services, pinned questionnaire versions, and answer counts are all derived server-side from the session and its RC-2 pinned record (`extra="forbid"` rejects any of those fields with 422).
- **`CompletionService`** — resolves via the shared `campaign_resolver.load_flow_session` helper (**RC3-E**: extracted from `QuestionnaireService._load_flow_session`, which now calls it — one implementation of the 404/410 session-load semantics). `.strip()` only on customer text — internal whitespace/newlines/casing preserved; never rewritten/summarised/logged/placed on the bus.
- **Idempotency (RC3-B)**: first submit creates the row + enqueues exactly one event; a replay after the session is terminal returns the existing state with `already_submitted`/`already_collected` set, creates no second row, emits no second event, and **ignores the replay body** (documented on the endpoint). Wrong flow / wrong state → 409; expired → 410; unknown/inactive campaign → 404/410; unknown session → 404; empty-after-strip or over-limit text → 422.
- **Events** (additive to `EVENT_REGISTRY`): `review.private_feedback_submitted` (`rating`, `private_feedback_id`, `text_length`) and `review.review_collected` (`rating`, `review_collection_id`, `service_ids`, `question_set_version_ids`, `question_count`, `answered_count`, `words_length`). **Content-free** — no feedback text / customer words. Full `business_id→location_id→campaign_id→session_id` chain. Enqueued inside the same DB transaction as the row + state change, drained by the existing `review-event-publisher` (no worker/infra change).
- **Config** (+ `.env.example`): `REVIEW_PRIVATE_FEEDBACK_MAX_LENGTH=4000`, `REVIEW_WORDS_MAX_LENGTH=5000` (**RC3-F**), `REVIEW_COMPLETION_RATE_LIMIT=60` (**RC3-D**).
- **Deferred to RC-6** (deliberate): the console feedback inbox fields (`viewed_at`, internal status/notes) are **not** on `private_feedback` — RC-3 ships the capture half only.
- **Tests**: **45 new** review-service tests (total **130**, all green on a fresh DB) + `shared-lib` registry test extended to 9 `review.*` events (`shared-lib` **204** green). Covers ratings 1/2/3 feedback + 4/5 words, wrong-route + prerequisite-state 409s, duplicate idempotency (one row, one event, replay body ignored), expiry 410, inactive campaign 410, invalid session 404, empty/over-limit 422, exact byte-for-byte word/feedback persistence, content-free event payloads, event `service_ids`/`version_ids`/`answered_count` derived from the pinned session record, DB `unique(session_id)` backstop, both terminal transitions + no-repeat, wrong flow cannot bypass state, dedicated IP rate limit, **the questionnaire generator is invoked 0 times across the RC-3 flow**, `/feedback` never returns a Google URL, `extra="forbid"` rejects client-supplied pinned fields. OpenAPI: 30 → 32 paths (`+/feedback`, `+/words`). Migration `base→head→base→head` roundtrip verified clean on a fresh schema. `docker compose config` valid (no compose/nginx/CI change in RC-3).

### RC-4 as built (AI-generated customer review)

The customer-facing AI layer for the GOOGLE / 4-5 star route only. Runs in the **public customer runtime** (deliberately different from RC-2-AI, which is config-time). Explicitly customer-triggered — `POST /words` (RC-3) still calls no generator. **No Google API / OAuth / submission / copy / redirect** (RC-5+). Ships the full interface + boundary + a deterministic **template** provider + persistence/lifecycle; a real LLM provider is still pending (no SDK added). Approved corrections 1-5 applied.

- **Migration `f1a7c4e93d28`** (revises `a9c3f5e21b64`, additive): one enum `generated_review_status_enum` (`SUCCEEDED`,`FAILED`) and one table `review.generated_reviews` — **one immutable row per generation *attempt***. Columns: `session_id`/`review_collection_id`/`campaign_id`/`location_id`/`business_id` (same-schema FK CASCADE), snapshot `rating`, `attempt` (`unique(session_id, attempt)`), `status`, `error_kind` (**plain `varchar(32)`**, ops taxonomy — no enum), `is_current` (**partial-unique `(session_id) WHERE is_current`** → the current review, O(1)), `generated_text`/`generated_text_char_count` (AI output, immutable, NULL when FAILED), `edited_text`/`edited_text_char_count`/`edited_at` (customer edit of *this* attempt, NULL until edited), `provider`/`model`/`prompt_tokens`/`completion_tokens`, `input_hash` (sha256 of the full input), `input_snapshot` (**redacted** JSONB — structure/counts/version-ids/context-keys only; **no verbatim customer words or answer text**), `question_set_version_ids[]`/`service_ids[]` (server-derived audit), `succeeded_at`/`failed_at`. No change to `session_state_enum` / `review_sessions` / `review_collections` / any RC-1/2/3 object. Downgrade drops the table + type and **refuses (actionable `RAISE`)** if any row exists; `base→head→base→head` verified clean on a fresh schema, and the guard verified firing with a seeded row.
- **No new `SessionState`** — generation status lives only on `generated_reviews`; `REVIEW_COLLECTED` stays terminal and valid through every failure. Three text fields stay distinct: `review_collections.customer_words` (RC-3 source, **read-only** in RC-4) · `generated_text` (immutable) · `edited_text`.
- **AI boundary** (`app/services/ai/`): `ReviewGenerator` port + `ReviewGenerationInput`/`GroundedAnswer`/`ReviewGenerationResult` frozen dataclasses (expanded from the RC-1 stub — structured `qa` list + explicit style fields replace the old `answers: dict`). `factory.get_review_generator()` dispatches on `REVIEW_AI_PROVIDER`: `template` → `providers/template_review_generator.TemplateReviewGenerator` (**deterministic structural stub — NOT an LLM**, stitches only supplied text, `provider="template"`); `none` (default) / any real name → an `_UnconfiguredReviewGenerator` whose `.generate()` raises `NotImplementedError` → the service turns it into a clean 502 with **nothing persisted** (never a DI-time 500).
- **`ReviewGenerationService`** — `generate` / `regenerate` / `get_current` / `save_edit`. Input is built entirely server-side from the session + `review_collections` + pinned `session_selected_services` + `questions` + `session_answers` + `get_effective_context` (owner ∪ super-admin, **super-admin wins per key**, empty never overrides — reused from RC-1/RC-2-AI). The request body is `{session_token}` (+ `{text}` for edit); `extra="forbid"` rejects any `rating`/`service_ids`/`business_id`/… with 422. `.strip()` only on all text.
- **Grounding** — provider prompt design + the structured facts/style split is the primary mechanism. `_validate_output` is a **plausibility / anti-garbage backstop only** (format, length, control-chars, minimum lexical overlap `REVIEW_AI_MIN_INPUT_OVERLAP_RATIO=0.35`) — **not** factuality verification; no comment/docstring/API/event/doc calls it hallucination detection (Correction 2). A legitimate heavy paraphrase failing here is a retryable 502.
- **Versioning** — every attempt (SUCCEEDED and FAILED) is an immutable append-only row; `regenerate` is a new row and moves `is_current`; the prior row (and its `edited_text`) is never overwritten. `POST /review` is idempotent (returns the current one, no provider call). Edits are explicit (`PUT /review/text`), `.strip()`-only, `≤ REVIEW_EDIT_MAX_LENGTH=1500`; `generated_text` and `customer_words` untouched.
- **Caps (Correction 3)** — `REVIEW_AI_MAX_GENERATIONS_PER_SESSION=3` counts **successes only**; `REVIEW_AI_MAX_ATTEMPTS_PER_SESSION=10` counts **all** rows. A transient failure consumes one of the 10 but none of the 3, so a flaky provider never permanently locks out the customer. Over either → 429, no provider call.
- **Concurrency (Correction 5)** — the whole critical section (cap check → attempt allocation → provider call → validate → persist → `set_current` → enqueue → commit) runs under the Redis lock `review-gen:{session_id}` (TTL `timeout + 10s`); held → 409. If the lock backend is unavailable the op proceeds and the `(session_id) WHERE is_current` partial-unique is the backstop — a concurrent loser gets a 409 (`IntegrityError`→`ConflictException`), never a 500. Plus a per-IP `generation_rate_limit` (`review-generation` scope, 10/min) and a per-session rate window (`REVIEW_GENERATION_SESSION_RATE_LIMIT=3` / `…_WINDOW_SECONDS=300`).
- **Failure isolation** — provider timeout / error / unavailable / auth / malformed / output-validation each → **one `FAILED` row** (`error_kind` set) + a content-free `review.review_generation_failed` event, **committed** (so the failure survives the 502 — the request session's later rollback is a no-op), then a 502 with a coarse `retryable` hint in `errors[]` (never the internal `error_kind`). `provider="none"` → 502 with **no row**. The session, `review_collections`, and `is_current` are untouched in every case.
- **Public API** (`/api/v1/r/{public_token}/…`, no JWT, `generation_rate_limit`, `public_token`-in-path / `session_token`-in-body): `POST /review` (generate; idempotent), `POST /review/regenerate`, `GET /review?session_token=…` (`status` `ready`|`none`|`failed`), `PUT /review/text` (save edit). Response `review` object = `{generated_text, edited_text, effective_text, char_count, provider, model, created_at, edited_at}` — never `input_snapshot`/hashes/token counts.
- **Events (Correction 4)** (additive to `EVENT_REGISTRY`, content-free, full chain, same-txn enqueue, existing publisher): `review.review_generated` on **every** SUCCEEDED attempt incl. regenerations (`attempt` distinguishes; no separate "regenerated" event) — `rating`/`generated_review_id`/`attempt`/`provider`/`model`/`generated_text_length`; `review.review_generation_failed` on every FAILED attempt — `attempt`/`error_kind`; `review.review_edited` on the **first** edit of an attempt only — `generated_review_id`/`edited_text_length`.
- **Security / privacy** — customer / AI / edited text is never logged (ids, counts, lengths, provider, `error_kind` only) and never in an event. `input_snapshot` redacted. No new PII. Data that would reach a real provider (rating, business/niche/location names, service names, question prompts + customer answers, the customer's RC-3 words, style fields) is documented; provider-side retention is marked config/policy (`REVIEW_AI_PROVIDER_ZERO_RETENTION`, an ops assertion the app cannot enforce). `generated_reviews` CASCADE-deletes with the session — no RC-4 retention framework.
- **Config** (+ `.env.example`): `REVIEW_AI_TIMEOUT_SECONDS=30`, `REVIEW_AI_OUTPUT_MAX_CHARS=1200`, `REVIEW_AI_CONTEXT_MAX_CHARS=8000`, `REVIEW_AI_FIELD_MAX_CHARS=2000`, `REVIEW_AI_MIN_INPUT_OVERLAP_RATIO=0.35`, `REVIEW_AI_MAX_GENERATIONS_PER_SESSION=3`, `REVIEW_AI_MAX_ATTEMPTS_PER_SESSION=10`, `REVIEW_GENERATION_RATE_LIMIT=10`, `REVIEW_GENERATION_SESSION_RATE_LIMIT=3`, `REVIEW_GENERATION_SESSION_RATE_WINDOW_SECONDS=300`, `REVIEW_EDIT_MAX_LENGTH=1500`, `REVIEW_AI_PROVIDER_ZERO_RETENTION=false`.
- **Tests**: **45 new** review-service tests (total **175**, all green on a fresh DB) + `shared-lib` registry test extended to **12** `review.*` events (`shared-lib` **205** green). Covers 4/5-star eligibility, private-route 409 on all 4 endpoints + generator called 0 times, wrong-state 409, unknown token/session 404, expired 410, inactive 410; server-derived input (rejected body fields don't leak into `input_hash`/`service_ids`), pinned-version usage, customer-words usage, super-admin context precedence, redacted snapshot has no verbatim customer text; timeout/provider-error/malformed/empty/ungrounded → 502 + one FAILED row (`error_kind`) + `REVIEW_COLLECTED` intact + `is_current` unchanged; `provider="none"` → 502 + nothing persisted; idempotent generate (one row/event); regenerate (new row, `is_current` moves, prior edit retained, both `review.review_generated` with `attempt` 1 & 2); three-field separation; edit-before-generate 409; edit empty/over-limit 422; first-edit event only; success cap blocks; 3 timeouts don't consume the success cap (4th attempt allowed); attempt ceiling blocks even transient retries; lock-held → 409; degraded-mode still generates; partial-unique `is_current` backstop (`IntegrityError`); `get_current` states; content-free event payloads. **OpenAPI: 32 → 35 paths, +4 operations** (`/review` GET+POST, `/review/regenerate` POST, `/review/text` PUT). Migration `base→head→base→head` clean; downgrade guard verified firing with a seeded row. `docker compose config` valid (no compose/nginx/CI change in RC-4).

### RC-5 as built (copy + Google redirect)

The customer flow after RC-4: **generated / edited review → copy → Google redirect.** **Sendlo never submits to Google** — `/review/copy` returns the finished text + records the copy; `/review/redirect` returns the campaign's configured Google review URL as JSON and records the handoff; the client navigates. No Google API / OAuth / SDK / auto-post, no HTTP 302. No new `SessionState`; RC-5 never writes `review_sessions`. No RC-6 analytics. Approved decisions RC5-A…G locked as recommended.

- **Migration `c4d8e02f9a15`** (revises `f1a7c4e93d28`, additive, **no new enum**): one table `review.review_handoffs` — **one row per session** (`unique(session_id)`), created lazily on the first copy **or** first redirect. Columns: `session_id`/`review_collection_id`/`campaign_id`/`location_id`/`business_id` (same-schema FK CASCADE), snapshot `rating`; `copied_at` / `last_copied_at` / `copy_count` (default 0) / `copied_generated_review_id` (plain UUID); `redirected_at` / `last_redirected_at` / `redirect_count` (default 0) / `redirected_generated_review_id`; `google_review_url` (varchar(2048) — **snapshot of the URL the customer was actually sent to**, set on first redirect, never overwritten). **No review text.** Indexes on `business_id`, `campaign_id`. Downgrade drops the table and **refuses (actionable `RAISE`)** if any row exists; `base→head→base→head` verified clean; guard verified firing with a seeded row.
- **`ReviewHandoffRepository`** — `record_copy` / `record_redirect` are a single atomic `INSERT … ON CONFLICT (session_id) DO UPDATE SET copy_count = review_handoffs.copy_count + 1, last_… = :now, copied_at = COALESCE(review_handoffs.copied_at, :now), …` (SQL-side counter arithmetic + `COALESCE` for the immutable first-timestamp / URL snapshot), then a `populate_existing` re-select. A test runs **5 concurrent `record_copy` calls on independent committed connections → exactly one row, `copy_count == 5`** (no lost increments).
- **`HandoffService`** — `mark_copied` / `mark_redirected` / `get_state`. Guards (copy & redirect): `load_flow_session` (404/410) → `route == GOOGLE` (409) → `state == REVIEW_COLLECTED` (409) → a current **SUCCEEDED** `generated_reviews` row exists (409, **RC5-F**). `mark_redirected` also requires `effective_google_review_url` (campaign override else location default) to be non-null (409, **RC5-F**). A FAILED generation never unlocks copy/redirect (only SUCCEEDED rows are `is_current`). `get_state` skips the current-review guard (a read is always safe). The service has **no generator dependency** (asserted by a test).
- **Effective text** = the current attempt's `edited_text` if present, else its `generated_text` — resolved server-side; the copy response is the single source of truth. `source` (`GENERATED`|`EDITED`) is a coarse flag, not content.
- **Public API** (`/api/v1/r/{public_token}/…`, no JWT, dedicated `handoff_rate_limit` per-IP scope `review-handoff`, `public_token`-in-path / `session_token`-in-body, `extra="forbid"`):
  - `POST /review/copy` → `{effective_text, char_count, source, copied_at, copy_count}` — message `"Review ready to copy"`.
  - `POST /review/redirect` → `{google_review_url, redirected_at, redirect_count}` (**JSON, RC5-B**; client navigates) — message `"Google review link ready"`. **Never** "submitted"/"posted"/"published" (asserted).
  - `GET /review/handoff?session_token=…` (**RC5-D**) → `{copied, copied_at, copy_count, redirected, redirected_at, redirect_count, google_review_url_available}`.
  - No internal ids in any response.
- **Idempotency (RC5-G)** — every successful call is a `200`; the row is upserted; repeats bump `copy_count`/`redirect_count`, create no duplicate row, and **emit an event every time** (count in the payload). `copied_at`/`redirected_at`/`google_review_url` are set once. Wrong route/state/no-review/no-URL → 409; expired → 410; unknown token/session → 404; `extra` fields → 422. Copy and redirect are independent (redirect without copy is allowed).
- **Events (RC5-E)** (additive to `EVENT_REGISTRY`, content-free, full `business_id→location_id→campaign_id→session_id` chain, **same-DB-transaction enqueue** as the upsert, existing publisher):
  - `review.review_copied` — `generated_review_id`, `source` (`GENERATED`|`EDITED`, `Literal`-constrained), `effective_text_length`, `copy_count`. No text.
  - `review.google_redirected` — `generated_review_id`, `redirect_count`. **No URL**, no text.
- **Security / privacy** — review / customer text never logged (ids, counts, `source`, lengths only) and never in an event; `google_review_url` is business config (not PII), returned in the redirect response + snapshotted, never logged or evented. No new PII. `review_handoffs` CASCADE-deletes with the session — no RC-5 retention framework. Cross-session access prevented by `load_flow_session`.
- **Config** (+ `.env.example`): `REVIEW_HANDOFF_RATE_LIMIT=30` (**RC5-C**, scope `review-handoff`).
- **Tests**: **30 new** review-service tests (total **205**, all green on a fresh DB) + `shared-lib` registry test extended to **14** `review.*` events + a `source`-constraint test (`shared-lib` **207** green). Covers copy happy path + `source` GENERATED/EDITED, copy twice (count 2, `copied_at` immutable, one row, two events), copy after regenerate (tracks new current), private-route / wrong-state / no-review / FAILED-only-generation → 409, unknown token/session 404, expired/inactive 410, `extra` fields 422, content-free copy event; redirect happy path (location URL), campaign-override precedence, no-URL 409, redirect twice (snapshot immutable even after the campaign URL changes), redirect-without-copy allowed, content-free redirect event (no URL); `get_state` progression + wrong-route 409; **5-way concurrent upsert → count 5, one row**; DB `unique(session_id)` backstop (`IntegrityError`); `HandoffService` has no generator param; per-IP rate limit → 429; no-JWT; response wording never says "submitted/posted/published". **OpenAPI: 35 → 38 paths, +3 operations** (`/review/copy` POST, `/review/redirect` POST, `/review/handoff` GET). Migration `base→head→base→head` clean; downgrade guard verified firing with a seeded row. `docker compose config` valid. **No Google API / OAuth / SDK / submission introduced** (source-scan verified). RC-2/RC-3/RC-4 behaviour unchanged (their suites green; no writes to `review_sessions`; RC-4 `GET/POST /review*` untouched).

### RC-6 as built (owner analytics)

The business-owner analytics surface — **read-only, live queries over review-service's own operational tables** (RC-1…RC-5 rows), creator-JWT scoped by `business.user_id`. No `analytics-service` change, **no new event, no new worker, no compose/Nginx/CI change, no new tenancy model.** Matches the RC-0 lock ("review-service owns authoritative analytics from its own DB; the owner dashboard must never depend on RabbitMQ delivery"). Decisions RC6-A…K locked as recommended.

- **`analytics-service` audited, deliberately NOT wired in** — it currently subscribes to **zero** `review.*` events, is keyed on `workspace_id` (= `user_id`, no `business_id` concept), and `daily_workspace_metrics` has no per-entity dimensioning. Feeding `review.*` into it would need an event-contract change (forbidden) or a new tenancy dimension (forbidden). It stays available, unblocked, for a **future separate** cross-product task exactly as RC-0 intended.
- **Migration `b3e7d1a52c98`** (revises `c4d8e02f9a15`) — **index-only, additive, fully reversible, no data guard**: 6 composite `(campaign_id, <timestamp>)` indexes (`review_sessions` × `started_at`/`rated_at`, `generated_reviews.created_at`, `review_handoffs.created_at`, `review_collections.submitted_at`, `private_feedback.submitted_at`) to keep the date-range group-bys index-bound. **No new table, no enum, no column, no `session_state` change.** `base→head→base→head` clean; `downgrade()` drops exactly those 6.
- **`AnalyticsRepository`** — every method is a `SELECT`; **no `INSERT`/`UPDATE`/`DELETE`, no event enqueue, no worker** (source-grep verified). Reads only counts / categories / booleans / timestamps: `state`, `rating`, `route`, `service_id`, `question_set_version_id`, `generated_reviews.status`/`error_kind`/`provider`, `edited_text IS NOT NULL` (boolean). Conditional aggregates (`count(*) FILTER (WHERE …)`) for the funnel in one query; per-campaign `GROUP BY` variants; `generate_series`-free dense-fill timeseries.
- **`AnalyticsService`** — `_scope(user_id, business_id, campaign_id?, location_id?)`: `BusinessRepository.get_owned` → 404; a `location_id` not on that business → 404; a `campaign_id` not under it → 404; otherwise the owned campaign-id set (empty ⇒ zero responses, not an error). All time windows are half-open **UTC** `[from 00:00Z, to+1d 00:00Z)`; ranges via `sendlo_shared.period` (reused from analytics-service), capped at `REVIEW_ANALYTICS_MAX_RANGE_DAYS`. Conversions are **computed, never stored**; `overview` adds period-over-period deltas via `DateRange.previous()`. **"Today" is included and its numbers are live/partial** — no rollup, no "day isn't over" exclusion.
- **Funnel (RC6-J: starts at `session_started`, `page_viewed` deferred)** — `sessions_started` → `rating_selected` → `rated_positive`/`rated_negative` → `service_selected` → `questionnaire_completed` → `reviews_collected` → `reviews_generated` → `reviews_edited` → `reviews_copied` → `google_redirected`; plus `sessions_abandoned` (derived: `expires_at < now()` and non-terminal `state` — no new state, no new event). **RC-7 update:** RC-7 retention is redaction-only — it deletes no session row, so `sessions_abandoned` and every other RC-6 number stay fully recomputable after retention runs (proven by the RC-7 RC-6-parity test). The deferred rollup (RC6-D/RC6-F) is only needed if analytics beyond `REVIEW_ANALYTICS_MAX_RANGE_DAYS` is ever required.
- **API** (creator JWT, `prefix="/review"`, no per-route limiter — consistent with the other console routers): `GET /api/v1/review/analytics/{overview, funnel, campaigns, timeseries, ratings, services}`. Filters: `business_id` (required), `campaign_id?`, `location_id?`, `period`/`date_from`/`date_to`. `timeseries` takes `metric ∈ {sessions_started, sessions_rated, reviews_collected, private_feedback, reviews_generated, reviews_copied, google_redirects}` (422 otherwise). **OpenAPI: 38 → 44 paths, +6 operations** (all GET).
- **Privacy (RC6-I, absolute)** — responses/logs carry only counts, category labels, booleans, ISO dates, ratios. **Never** `customer_words`, `feedback_text`, `session_answers` content, `generated_text`, `edited_text`, `input_snapshot`, `ip_hash`, `device`, `referrer`, `session_token`, `public_token`, `google_review_url`, `correlation_id`, or any PII. A recursive response scan in the API tests asserts none of those keys/substrings appear.
- **Idempotency/concurrency: N/A** — read-only, writes nothing, consumes no events, runs no worker.
- **Config** (+ `.env.example`): `REVIEW_ANALYTICS_MAX_RANGE_DAYS=366`.
- **Tests**: **19 new** review-service tests (total **224**, all green on a fresh DB); **`shared-lib` unchanged at 207** (RC-6 adds no event). Covers: empty-business all-zeros, full 10-session funnel with exact per-stage counts, conversion math, **UTC day boundary** (23:59:59 vs next-day 00:00:00, inclusive range end), business isolation between users (+ cross-user 404), campaign/location scoping + `campaign_id`/`location_id` 404s + owned-empty-location = zeros, abandoned-session detection (redirected ≠ abandoned even if expired), rating distribution + average, per-service selection/completion/generation/copy, dense timeseries + the `reviews_generated` distinct-session path, `error_kind` counts via repo, per-campaign summary + deltas, funnel-endpoint shape; API: all 6 endpoints 200 + shape + **recursive privacy scan**, 401 no-JWT, 404 other user's business, 404 campaign-not-owned, 422 inverted/over-cap/unknown-period/unknown-metric, **generator invoked 0 times across all analytics calls**. Migration `base→head→base→head→base→head` clean. `docker compose config` valid and **unchanged**. **No `analytics-service` / `shared-lib` / `infra` / compose / CI change; no new event; no new `SessionState`; no `review_sessions` write** (all source-grep verified). RC-1…RC-5 suites green (205 unchanged within the 224).

### RC-7 as built (retention: redaction + published-outbox pruning)

Operational lifecycle hardening — **content-first, no deletion of any session row**. A dedicated `review-retention-worker` process (Postgres-only: no RabbitMQ, no Redis) runs two idempotent maintenance passes on a schedule. Decisions RC7 locked as: **redaction-only (no hard purge, no purge flag/horizon/query, no `DELETE FROM review_sessions`, no RC-6 date-range floor)**, no `ABANDONED` state, no Redis lock, no `generated_reviews.redacted_at`, no rollup, no event, no `analytics-service`/`shared-lib`/Google/frontend/CI change.

- **`retention_anchor_at`** — the retention clock start: the *latest lifecycle timestamp available for the session*, `GREATEST(started_at, rated_at, questionnaire_completed_at, completed_at)` (Postgres `GREATEST` ignores NULLs; `started_at` is always set). A session is a redaction candidate once its anchor is older than `REVIEW_RETENTION_REDACT_AFTER_DAYS` (default **90**, engineering default — **not** a stated legal/product policy) and `redacted_at IS NULL`.
- **Stage 1 — session redaction** — for a batch of aged sessions, in one transaction: null `review_sessions.ip_hash` / `device` / `referrer`, set `session_token=''`, stamp `redacted_at=now()`; null `session_answers.text_value`; set `review_collections.customer_words=''` and `private_feedback.feedback_text=''` (both `NOT NULL` — the `*_char_count` columns preserve the analytic signal); null `generated_reviews.generated_text` / `edited_text` / `input_snapshot`; null `review_handoffs.google_review_url`. **Everything RC-6 reads is preserved** — `state`, `rating`, `route`, all timestamps, `campaign_id`, `*_char_count`, `edited_at`, version/service id arrays, counts. `review_sessions.redacted_at IS NOT NULL` is the single invariant meaning "this session's customer-content cleanup is done"; there is no per-child marker.
- **Stage 2 — published-outbox pruning** — `DELETE` `review_outbox` rows that have been `PUBLISHED` since before `REVIEW_RETENTION_OUTBOX_PUBLISHED_AFTER_DAYS` (default **14**). **PENDING and FAILED rows are never touched** — cannot race the publisher, which only reads `PENDING`.
- **Archival statement** — Review Collector does **not** promise indefinite archival of generated or edited review content; it is operational customer content and is redacted after the configured retention period. A permanent review archive, if ever required, is a separate architecture.
- **RC-6 `reviews_edited` predicate** changed from `edited_text IS NOT NULL` to **`edited_at IS NOT NULL`** (a content-free timestamp) so redaction of `edited_text` leaves the metric numerically identical.
- **Migration `d9a4c7e10b62`** (revises `b3e7d1a52c98`) — additive: `review_sessions.redacted_at TIMESTAMPTZ NULL`; the global `UNIQUE (session_token)` becomes a **partial** unique index `WHERE redacted_at IS NULL` (redacted rows share the `''` sentinel; no public path looks a session up by `''`); partial indexes `ix_review_sessions_redact_candidates (started_at) WHERE redacted_at IS NULL` and `ix_review_outbox_published_processed (processed_at) WHERE processing_status='PUBLISHED'`. `downgrade()` restores the plain unique constraint + drops the column/indexes, and **refuses (actionable RAISE)** if any `session_token` is duplicated. `base→head→base→head` clean on a DB with no redacted rows. Migration convention: plain `op.create_index` (matches every prior review migration; no `CONCURRENTLY`).
- **Worker** — `run_once()` / `run_forever()` / `__main__`, same shape as `review_event_publisher.py`; **one transaction per batch**, `SELECT … FOR UPDATE SKIP LOCKED` (safe under ≥2 instances), `REVIEW_RETENTION_BATCH_SIZE` (500) × `REVIEW_RETENTION_MAX_BATCHES_PER_TICK` (50) per tick, `REVIEW_RETENTION_POLL_INTERVAL_SECONDS` (3600); a failing batch is logged and ends that phase for the tick (retried next tick — both passes idempotent). Structured log `review_retention.sweep_complete` (counts + duration). New `review-retention-worker` service in `docker-compose.yml` (the single infra change), reusing the review-service image with `command:` override + the shared worker heartbeat healthcheck.
- **Config** (+ `.env.example`): `REVIEW_RETENTION_REDACT_AFTER_DAYS=90`, `REVIEW_RETENTION_OUTBOX_PUBLISHED_AFTER_DAYS=14`, `REVIEW_RETENTION_BATCH_SIZE=500`, `REVIEW_RETENTION_MAX_BATCHES_PER_TICK=50`, `REVIEW_RETENTION_POLL_INTERVAL_SECONDS=3600.0`.
- **Files** — add `app/workers/retention_worker.py`, `app/services/retention_service.py`, `app/repositories/retention_repository.py`, `alembic/versions/d9a4c7e10b62_rc7_retention.py`, `tests/_rc7_helpers.py`, `tests/test_retention_service.py`, `tests/test_retention_worker.py`; modify `app/models/review_session.py` (+`redacted_at`, partial unique index), `app/models/review_outbox.py` (+ partial index), `app/core/config.py`, `.env.example`, `app/repositories/analytics_repository.py` (`reviews_edited` predicate), `docker-compose.yml`, and these three docs.
- **Tests** — new `test_retention_service.py` + `test_retention_worker.py`; the **RC-6 parity test** is a hard acceptance criterion: an 8-session cohort (redirected/copied/edited/generated/collected/questionnaire/negative-rated/abandoned) aged past the horizon, all 6 analytics endpoints + `reviews_edited` + `sessions_abandoned` snapshotted, redaction run, re-snapshotted → **identical**. Plus: anchor = latest lifecycle timestamp, redaction idempotency, `''` sentinel under the partial unique index, redacted-session handoff endpoint unreachable (intentional), outbox prune touches only old `PUBLISHED` (FAILED/PENDING/recent retained), worker batching + `MAX_BATCHES_PER_TICK` + batch-failure isolation, `run_forever` heartbeat + clean shutdown. **`shared-lib` unchanged; no new event; no new `SessionState`; no session row deleted.**

### RC-8 as built (completion race safety + retention-worker health)

A repository audit (RC-8 AUDIT, not separately documented here) surfaced two narrow, evidence-backed gaps against the RC-1…RC-7 baseline; only those two were approved and implemented — **no other audit finding was actioned**.

- **RC8-1 — RC-3 completion race safety.** `submit_private_feedback` / `submit_words` were check-then-act: two genuinely concurrent submissions for the same session could both pass the pre-write state check, and the loser's `INSERT` (against `uq_review_private_feedback_session` / `uq_review_review_collections_session`) could raise an unhandled `IntegrityError`, surfacing as a generic 500 instead of the documented `already_submitted` / `already_collected` idempotent 200 (RC3-B). Fixed by mirroring RC-4's already-established pattern (`GeneratedReviewRepository.set_current`'s "a lost race raises `IntegrityError`, the caller handles it"): `CompletionService` now takes `session: AsyncSession` directly (same shape as `ReviewGenerationService`'s `self._db`); the row-create + session-state-transition pair in each method is wrapped in a narrow `try/except IntegrityError`; on catch, `await self._db.rollback()` (required — Postgres aborts the transaction on the failed `INSERT`) then `await self._db.refresh(session)` (so `session.state` reflects what the winner actually committed, since the API route serializes it into the response), then the same idempotent result shape the pre-existing state-check branch already returns. The event enqueue sits after the guarded block, so the loser — which returns inside the `except` — never reaches it: exactly one row, exactly one event, always 200, never 500. No new abstraction, no schema/API/event/rate-limit change; `CompletionService`'s three construction call sites (`deps.py`, `_rc4_helpers.py`, `test_completion_service.py`) updated for the new required `session=` kwarg.
- **RC8-2 — retention-worker heartbeat reflects Postgres health.** `retention_worker.run_forever` called `run_heartbeat()` with no `is_healthy`, so a sustained Postgres outage (during which each batch's own try/except — there to isolate one bad batch, not to hide a dead dependency — keeps the tick loop alive) could report the worker healthy indefinitely while it did no actual retention work, unlike `review_event_publisher` which already reflects its own dependency (`is_healthy=rabbitmq_client.check_connection`). Fixed with the one-line equivalent: `run_heartbeat(is_healthy=database.check_connection)`, reusing the same `Database.check_connection` the `/health` endpoint already uses. No retention behavior changed — `run_once`, batch limits, transaction boundaries, and per-batch failure isolation are untouched.
- **Explicitly out of scope for RC-8** (audit findings noted but not actioned): the Redis-down-fails-rate-limiting behavior and the unsafe `jwt_secret_key`/`admin_service_credential`/`cors_origins` defaults are `shared-lib`-scoped and forbidden to touch; the redundant `review_sessions` index, unbatched analytics round trips, dead `generation_error_kinds`/`generation_providers` analytics-repo methods, outbox FAILED-row visibility, the missing HTTP-level full-journey test, and worker SIGTERM handling were all left for a future phase.
- **Files** — modified only: `app/services/completion_service.py`, `app/api/deps.py`, `app/workers/retention_worker.py`, `tests/_rc4_helpers.py`, `tests/test_completion_service.py`, `tests/test_completion_public_api.py`, `tests/test_retention_worker.py`. **No new file, no migration, no new table/index/enum/event/route, no `SessionState` change, no `shared-lib`/`analytics-service`/infra/CI change.**
- **Tests** — 5 new (2 service-level genuine-concurrency tests — real, independent `database.session_scope()` transactions raced via `asyncio.gather`, not a sequential replay — for `/feedback` and `/words`; 2 HTTP-level genuine-concurrency tests — two real overlapping `TestClient` requests fired from separate OS threads — for the same two endpoints; 1 retention-worker heartbeat test asserting the heartbeat file is *not* touched while `database.check_connection` reports unhealthy and resumes once it recovers). review-service **241 → 246**; `shared-lib` unchanged at **207**. Migration head unchanged at `d9a4c7e10b62`; OpenAPI unchanged at 44 paths / 59 operations; `docker compose config` unchanged and valid.

### RC-9 as built (Worker Operational Hardening: outbox visibility + graceful SIGTERM)

An RC-9 repository audit (RC-9 AUDIT, not separately documented here) found no P0/P1 code-level defect and identified two narrow, tightly-related worker-operations gaps: no aggregated signal for a stuck/permanently-failing outbox, and no graceful shutdown path for either worker. Only those two were approved and implemented.

- **RC9-1 — outbox publishing visibility, folded into `GET /health`.** `ReviewOutboxRepository` gains two read-only methods, `count_failed()` and `oldest_pending_age_seconds(now=)` (the latter `None` when no `PENDING` row exists). `app/main.py::health_check()` gains a third dependency key, `outbox_publishing`, computed as `failed_count < REVIEW_OUTBOX_FAILED_ALERT_THRESHOLD (default 5) AND (oldest_pending_age_seconds is None OR < REVIEW_OUTBOX_STALE_PENDING_SECONDS (default 21600 = 6h))` — thresholds, not zero-tolerance: a handful of FAILED rows or one row still inside a normal backoff cycle must not flip health (capped exponential backoff alone can legitimately keep a row `PENDING` for a few hours). The whole check is wrapped in `try/except`, logging a warning and reporting `False` on any failure (e.g. Postgres unreachable) rather than ever raising out of `/health` — verified by a dedicated test that a transient DB failure during the check degrades gracefully instead of 500ing. No new endpoint; no new table; no migration.
- **RC9-2 — graceful `SIGTERM` in both review-service workers.** Neither `retention_worker.py` nor `review_event_publisher.py` trapped `SIGTERM`, so `docker stop` killed them via the OS default action, skipping their `finally:` cleanup (bounded blast radius by transaction-per-batch design, but no graceful drain). Fixed **locally in each worker** (explicitly not in `shared-lib`, per the locked scope decision): `run_forever()` now installs `loop.add_signal_handler(signal.SIGTERM, ...)`, setting an `asyncio.Event` that the polling loop checks; the previously-unconditional `asyncio.sleep(poll_interval)` becomes an interruptible `asyncio.wait_for(shutdown.wait(), timeout=poll_interval)` so a signal breaks the wait immediately rather than waiting out the full interval (up to 1h for retention). No change to `run_once`, batch limits, transaction boundaries, or per-batch failure isolation in either worker.
- **Testing note (correctness-of-verification, not scope):** the first SIGTERM test implementation sent a real `SIGTERM` to the pytest process itself (`os.kill(os.getpid(), ...)`), relying on `loop.add_signal_handler` to intercept it — this works and never risked killing the test run, but empirically (~10–15% of full-suite runs) left the shared module-singleton `database` connection pool in a state that caused an unrelated, later test to fail with an asyncpg cross-event-loop error, for reasons not fully root-caused (isolating the worker's own `database` reference behind a throwaway engine measurably reduced but did not eliminate it). Switched to spawning the worker as a genuine child process (`subprocess.Popen([sys.executable, "-m", "app.workers.<worker>"])`), sending it a real `SIGTERM`, and asserting a clean exit code (0, not killed) plus the `sigterm_received` log line — this fully isolates the worker's event loop/connection pool from pytest's own, is a more faithful reproduction of how the signal actually arrives in production (a separate container), and resolved the flakiness (10/10 full-suite runs clean afterward, versus consistent flakiness before).
- **Explicitly out of scope for RC-9** (audit findings noted but not actioned): the full HTTP-level end-to-end journey test, a literal two-instance worker-concurrency test, the redundant `review_sessions` index, unbatched analytics round trips, dead `generation_error_kinds`/`generation_providers` analytics-repo methods, `google_review_url` format validation, the dead `review_ai_provider_zero_retention` config field, the Redis-down-fails-rate-limiting behavior, unsafe production secret/CORS defaults, hard purge, analytics rollups, and any platform-wide (`shared-lib`) signal-handling change were all left for a future phase.
- **Files** — modified only: `app/main.py`, `app/repositories/review_outbox_repository.py`, `app/core/config.py`, `.env.example`, `app/workers/retention_worker.py`, `app/workers/review_event_publisher.py`, `tests/test_outbox_publisher.py`, `tests/test_retention_worker.py`; added only `tests/test_health_endpoint.py`. **No migration, no new table/index/enum/event/route, no `SessionState` change, no `shared-lib`/`analytics-service`/infra/CI change.**
- **Tests** — 8 new: `ReviewOutboxRepository.count_failed()`/`oldest_pending_age_seconds()` correctness (2); 4 `GET /health` tests (quiet → healthy, below both thresholds → healthy, over the FAILED threshold → unhealthy + overall `degraded`, stale `PENDING` → unhealthy); 2 subprocess-based real-`SIGTERM` tests (one per worker) asserting a clean exit code and the shutdown log line. review-service **246 → 254**; `shared-lib` unchanged at **207**. Migration head unchanged at `d9a4c7e10b62`; OpenAPI unchanged at 44 paths / 59 operations; `docker compose config` unchanged and valid. Full suite verified clean across 10 consecutive runs after the subprocess fix (vs. intermittent failures before it).

---

## Part 0 — Decisions locked after RC-0 review (2026-09-03)

| # | Item | Locked decision |
|---|---|---|
| 1 | Service | **`review-service`**, schema `review`, port `8023`. |
| 2 | Structure | **One service**, public module + authenticated module (+ `/internal/*` for admin-service). |
| 3 | Customer domain | **`sendlo.one` as a dedicated Nginx `server` (vhost)**, routing `/r/{token}` (and the public API) to `review-service`. The existing catch-all vhost is untouched. |
| 4 | AI | **Provider abstraction inside `review-service`** for now — see the anti-corruption boundary in §3.7. Designed so RC-4's internal client can be replaced by the future shared AI service with **no change outside `app/services/ai/`**. |
| 5 | Analytics | **`review-service` owns authoritative operational/product analytics** from its own DB; **also** emits `review.*` events (via outbox) to `analytics-service`. The owner dashboard must never depend on RabbitMQ having delivered an event. |
| 6 | QR storage | **No image files stored.** The canonical object is `public_review_url`; QR (PNG/SVG/branded) is rendered on demand from that URL. |
| 7 | Workspace / tenancy | **No workspace/tenant implementation now.** `user_id`-scoped, with workspace-ready naming where it costs nothing. |
| 8 | Business context | **Owner + Super-Admin provenance**, with explicit precedence + versioning + a current/active version pointer. GMB-independent (pattern borrowed from `gmb_business_context`, not the table). |

### RC-1 scope (approved)

Production foundation only:

1. New `review-service` (skeleton from `whatsapp-service`) + infra wiring: `infra/postgres/init-schemas.sql`, `docker-compose.yml`, `infra/nginx/conf.d/sendlo.conf` (incl. the `sendlo.one` vhost), CI matrix. Add `whatsapp-service` to the CI matrix **only** as a consequence of having to edit that file for `review-service` — no other unrelated fixes.
2. **Campaign** — authenticated CRUD: owner (`user_id`), location, name, opaque public token, `google_review_url`, `is_active`, `settings`, timestamps. Customer URL is `https://sendlo.one/r/{opaque-token}` — **never a DB id**.
3. **Review session** — campaign ref, anonymous session identifier, rating, state, `started_at` / `completed_at` / `expires_at`, timestamps. No customer auth.
4. **Public API contract** — `GET /api/v1/r/{token}`, `POST /api/v1/r/{token}/session`, `POST /api/v1/r/{token}/rating` (exact REST shape to match existing conventions). **No JWT.** IP-based rate limiting via the RC-0 pattern.
5. **Rating-first state machine** — server-enforced: `START → RATING_REQUIRED → (4–5 ⇒ GENERATE_FLOW | 1–3 ⇒ PRIVATE_FEEDBACK_FLOW)`. The backend owns every transition; a client cannot re-POST a different rating to skip state.
6. **Business context foundation** — owner-provided + admin-provided context, provenance, version, active-version pointer, timestamps. GMB-independent.
7. **Google URL** — `campaign.google_review_url`, provided by owner/admin. No OAuth, no Google API, no GMB.
8. **Analytics foundation** — event vocabulary defined now (at least `review.page_viewed`, `review.session_started`, `review.rating_selected`; full list reserved). Authoritative counts from `review-service` DB; outbox → `analytics-service`.
9. **Correlation chain** designed in from the start: `business_id → campaign_id → location_id → session_id → event`, carried on every `review.*` event, so campaign/location/rating/service/question/session/event drill-down is possible later **without storing PII**.

### Explicitly NOT in RC-1

❌ AI generation / any provider calls  ❌ Google API / GMB integration  ❌ full niche/service/questionnaire engine  ❌ Google publishing automation  ❌ dashboard UI  ❌ workspace/tenant migration  ❌ customer accounts/login  ❌ private-feedback UI beyond the state-machine branch + persistence stub

### Roadmap

`RC-0 ✅ audit → RC-1 core + campaign + public session + rating → RC-2 niche/service/questionnaire engine → RC-3 private feedback + review collection → RC-4 AI review generation → RC-5 copy + Google redirect → RC-6 analytics + business dashboard → RC-7 production hardening (retention) → RC-8 audit-driven fixes (completion race safety + retention-worker health) → RC-9 worker operational hardening (outbox visibility + graceful SIGTERM)`

RC-5 stays a separate phase despite being small — it is the clean, measurable milestone for the Google handoff.

---

## Part 1 — What the backend actually is today (code-verified)

### 1.1 Services

There are **11** FastAPI services now, not the 10 in `00-current-state.md` (that doc was audited 2026-08-22; `whatsapp-service` landed after). All share one Postgres instance, one RabbitMQ broker, one Redis, and the `sendlo_shared` library.

| Service | Port | Public via Nginx | Relevance to Review Collector |
|---|---|---|---|
| auth-service | 8015 | yes | Sole JWT issuer. Owns `auth.users`. No business/org entity. |
| instagram-service | 8016 | yes | Channel adapter pattern; workflow **execution** engine. |
| automation-service | 8017 | yes | Workflow **definition**/versioning pattern (data-driven step model). |
| webhook-service | 8018 | yes | **Reference pattern for a public, unauthenticated, fast-return ingestion endpoint.** |
| payment-service | 8019 | yes | Outbox pattern; `audit_log` pattern; plan/entitlement gating. |
| analytics-service | 8020 | partial | **Reference for event ingestion → daily rollups + a client-event ingestion API with an allowlist.** |
| admin-service | 8021 | yes (own JWT) | Separate trust domain. Proxies to every service's `/internal/*`. **This is how "Super Admin" reaches a service.** |
| gmb-service | 8022 | yes | **Closest domain analog** — `gmb_business_context`, `gmb_locations`, review sync, "AI reply" (not built). Google-coupled. |
| usage-service | internal only | no | Consumption ledger; not on any hot path. |
| notification-service | internal only | no | event → rule → template → channel. Binding an event ≠ acting on it. |
| whatsapp-service | internal only¹ | yes (`/api/v1/whatsapp`) | **Best "new service skeleton" template** (newest, cleanest). Has a realtime SSE/WS route precedent. |

¹ `whatsapp-service` exposes `8000` on the Docker network only; it is reached through Nginx, not a host port.

**Key gap for us:** `whatsapp-service` is **not in the CI test matrix** yet (`.github/workflows/ci.yml` lists 10 services; whatsapp is only wired as an `admin-service` sibling). Any new service must be added to that matrix explicitly.

### 1.2 Data / tenancy — the important one

- One physical Postgres 16 DB. **One schema per service**, baked into model metadata via `sendlo_shared.models.build_base(schema)`. Schemas are pre-created in `infra/postgres/init-schemas.sql` — **adding a new service means editing that file** (it currently ends at `whatsapp`).
- **No cross-schema foreign keys anywhere.** Cross-service references (`user_id` on nearly every table) are plain UUID columns trusted from the JWT.
- **There is no `Workspace` / `Organization` / `Tenant` / `Business` entity anywhere in code.** Verified by grep across every service + shared-lib. Every row is scoped to a flat `user_id` = one `auth.users` row = "one business" today.
- `analytics-service` already uses the *name* `workspace_id` in its schema/params as a forward-compatible alias — but it is populated with the `user_id` value. This is the sanctioned "workspace-ready, user-scoped today" precedent.
- Tenancy migration path is already designed (ADR-0008, `03-data-architecture.md` §4): add `workspaces`/`workspace_members` to `auth`, backfill every user an implicit personal workspace, new schemas are "workspace-native from birth" **in naming**, existing tables get a nullable `workspace_id` only when a concrete multi-member need appears. **No one is asking us to build workspaces now.**

### 1.3 Auth & authorization

- **JWT:** HS256, issued only by `auth-service`. Claims: `sub` (user id), `type`, `exp`, `iat`, `jti`, `sid`, `iss`, `aud`. **No role claim, no tenant claim.**
- Every other service verifies with `sendlo_shared.security.build_current_user_id_dependency(secret, algorithm, issuer, audience)` → returns the user id string. That's the entire "who is this" mechanism.
- Authorization beyond identity is **local to each service** — ownership checks (`repo.get_owned_by_user(...)`) and a Redis-backed capability/entitlement gate. No platform RBAC for creators.
- **admin-service is a separate trust domain** — different JWT secret *and* audience; a creator token cannot decode against it. Admin mutations to another service are synchronous audited HTTP calls to that service's `/internal/*` routes, gated by the shared secret `ADMIN_SERVICE_CREDENTIAL` (+ `X-Admin-Service-Identity` / `X-Admin-User-ID` headers). `build_admin_service_auth_dependency(...)` is the callee-side guard.
- `/internal/*` routes are **never given a public Nginx location** — network position + shared secret only.

### 1.4 Public / unauthenticated endpoints (directly relevant to the QR flow)

`webhook-service` is the reference:
- Routes called by outside parties carry **no `Authorization` header and check none**.
- Verify integrity on the **raw request body** (HMAC, constant-time compare), return `200` fast, write a **durable outbox row**, let a **separate worker** do everything downstream.
- The standard response envelope can be bypassed with `PlainTextResponse` when an external contract requires it (Meta's `hub.challenge`).
- **Rate limiting** is `sendlo_shared.redis.build_rate_limit_dependency(redis, limit=, window_seconds=, scope=)` — keyed **by client IP** (`request.client.host`). This is the tool for an unauthenticated public surface.

`whatsapp-service/app/api/v1/realtime.py` adds a second precedent: a client-facing SSE/WebSocket stream authorized by a **short-lived Redis "ticket"**, with its own exact-match Nginx location and an extended `proxy_read_timeout`. Useful if the owner dashboard ever wants live updates.

### 1.5 Events

- One topic exchange `sendlo.events`, one DLX `sendlo.dlx`.
- Every event is a Pydantic `BaseEvent` subclass in `shared-lib/sendlo_shared/event_bus/events.py` (`event_id`, `event_name`, `event_version`, `correlation_id`, `occurred_at`), registered in `EVENT_REGISTRY` keyed by `event_name`, which is **also the routing key**. 34 events today (incl. `whatsapp_message.*`).
- Consumer idempotency: Redis lock `event_processed:{queue}:{event_id}`, 7-day TTL, released on handler failure.
- **Outbox pattern** (durable DB row + poller worker) for anything that must not be lost — `webhook-service` and `payment-service` are the reference implementations.
- **Rule from `subscription.*`:** an event that carries reporting/commercial significance must **carry the facts** (rating, campaign id, location id, business id…), not just a reference id that can change later.
- Adding a namespace is purely additive — new `BaseEvent` subclasses + `EVENT_REGISTRY` entries, no new exchange, no other producer/consumer touched.

### 1.6 Workers

Separate containers, **same image as the API sibling, different `command:`**. No HTTP port; health via a filesystem heartbeat (`x-worker-healthcheck` in `docker-compose.yml`, `sendlo_shared.health.run_heartbeat`). Rule: **the API process never does slow work.**

### 1.7 API conventions (non-negotiable)

- Response envelope `{success, message, data, errors, metadata}` — assembled by `sendlo_shared.app_factory.create_app()`.
- `/api/v1` prefix on every product route; `/health`, `/docs`, `/openapi.json` unversioned.
- Nginx (`infra/nginx/conf.d/sendlo.conf`) is the single public entry point in prod: one `upstream` + one `location /api/v1/<prefix>` block per service, exact-path, **no path rewriting**, plus a `/…/health` and a `/…/docs` + `/…/openapi.json` block. HTTPS is a commented-out template — **there is no TLS wired yet**. `server_name _` (one catch-all vhost).
- Additive only. Never change an existing field/status/route/event meaning (AGENTS.md §3).

### 1.8 Migrations

Per-service Alembic history, run against that service's schema only via `sendlo_shared.database.migrations.run_async_migrations`. Revision files are hex-prefixed (`f1a4d7c2b9e3_conversation_last_read_at.py`). Additive migrations only.

### 1.9 Analytics — how it already works

- `analytics-event-consumer` ingests ~27 domain event types into `analytics.raw_events`; `analytics-aggregation-worker` rolls them hourly into `daily_workspace_metrics` / `daily_platform_metrics` / `daily_active_entities`.
- Creator-facing read API `/api/v1/analytics/*` (JWT). Internal-only `/api/v1/platform-analytics/*` has **no public Nginx location** by design — reserved for the future Admin Panel over the internal network.
- Client-event ingestion `POST /api/v1/analytics/events`: **hard allowlist** of event names, per-IP/JWT rate limited, and a **"never business-critical" rule** — client events are stored with `product_area="product_usage"` and the aggregation workers never read them. **Business-critical metrics come exclusively from backend domain events**, which can't be lost to a closed tab / ad blocker.

### 1.10 What does NOT exist (all greenfield for us)

- **No QR-code generation anywhere.**
- **No AI / LLM integration anywhere.** `gmb-service` explicitly "never calls OpenAI"; its Phase-3 "AI reply" is unbuilt. The "AI Gateway" in `01-platform-architecture.md` is a *target* proposal, not code. No `anthropic` / `openai` / `claude` client, no prompt infra, no provider abstraction.
- **No generalized object storage.** MinIO exists but only `auth-service` uses it, only for avatars, only the `avatars` bucket is public-read.
- No public "business directory", no location model outside `gmb-service` (and that one is Google-resource-shaped).
- No `PaymentProvider`-style interface generalization; no tracing/metrics (hooks are no-ops).

### 1.11 Standing hazards (not ours to fix, but don't make worse)

- Real credential files are still committed under `secrets/` with the `.gitignore` patterns commented out. **Do not add secrets anywhere in the tree.**
- Docs drift is a known, repeated problem — trust code over prose.

---

## Part 2 — The closest existing analog: `gmb-service`

Worth studying because it already models "business context for AI generation" and "locations you opt in", but **it is not reusable as-is** — it is Google-coupled (OAuth, `google_client`, `google_*_resource` columns, review polling).

What to **borrow as a pattern**:

- `gmb_business_context`: deliberately generically named ("business context", not "review-reply context"), one row per location, **manually maintained, admin-authoritative**, `created_by_admin_id` as a plain nullable UUID (no FK), array columns for `forbidden_topics` / `preferred_phrases`, scalar `brand_tone` / `brand_instructions` / `language` / `sign_off`. This is almost exactly the "business context with provenance" the RC requirements ask for.
- `gmb_locations`: discovered rows default `enabled=false`; the owner opts a location in explicitly; per-location settings hang off it.
- `f2dabaa20990_review_retention_compliance` migration: precedent for a data-retention/PII-compliance migration on user-generated review content.
- `automation_settings`: per-location on/off + mode enum for the "AI" feature.

What to **not** borrow: the OAuth/account model, Google resource names, polling worker, `gmb.*` events.

---

## Part 3 — Review Collector architecture proposal

### 3.1 Shape: one new service, `review-service` (schema `review`)

A **new, narrowly-scoped microservice**, standard skeleton, following the `whatsapp-service` template. Not a module inside an existing service.

Why a new service (matches the `webhook-service` split rationale in `01-platform-architecture.md` §2):
- It has a **genuinely public, unauthenticated, higher-volume surface** (QR landing + session flow) with a different abuse / scaling / failure profile than any authenticated dashboard.
- It has its **own external handoff** (the configured Google review URL) — but, per your scope, **no Google API, no OAuth, no tokens**. That makes it deployable now, independent of `gmb-service`'s pending Google approval.
- Clean `review.*` event namespace, clean `/api/v1/review` + `/api/v1/r` route prefixes — zero collision with existing Nginx locations.

Why **one** service and not two (public-collector vs owner-console): unlike `webhook → automation`, the public flow here must **write session/answer/feedback data transactionally and read questionnaire config in the same request** — it is not fire-and-forget ingestion. Keep it one process, one schema (real FKs across Campaign → Session → Answer → Feedback → GeneratedReview, the same "densely relationally coupled" argument that put Contact/Order/Invoice in one modular monolith), with **two internal modules behind the existing `repository` + `service` boundary**:

```
review-service
├── app/api/v1/public/        # unauthenticated, IP-rate-limited, Nginx /api/v1/r/*
│     landing, session lifecycle, answers, generate, handoff beacons
├── app/api/v1/console/       # creator JWT, Nginx /api/v1/review/*
│     businesses, locations, campaigns, questionnaire config, feedback inbox, analytics read
├── app/api/v1/internal/      # ADMIN_SERVICE_CREDENTIAL, no Nginx location
│     super-admin business-context management, template library management
└── app/workers/              # event publisher / retention sweeper (see 3.6)
```

The public module is a clean extraction candidate later if its traffic ever justifies it (the `01-platform-architecture.md` §5 "module → service later" path).

### 3.2 Ownership & tenancy stance

- **Every RC table is `user_id`-scoped today**, exactly like every other service. "A business" = an `auth.users` row for now. Ownership enforced with the existing `get_owned_by_user` service-layer check pattern.
- **Every RC table is named workspace-ready**: the ownership column and the API path dimension are called `business` (a first-class RC entity — see 3.3), so a future `workspace_id` backfill (ADR-0008) is invisible to API clients.
- **Do not build `workspaces`/`workspace_members` as part of RC.** RC does not force tenancy; it is a clean consumer of whatever identity model exists.

### 3.3 Domain model (new `review` schema — all additive, no cross-schema FK)

```
businesses
  id, user_id, name, description, niche_id (FK niches, nullable),
  brand_tone, terminology jsonb, emphasize text[], avoid text[],
  seo_keywords text[], review_writing_prefs jsonb, additional_instructions text,
  source enum(BUSINESS_OWNER | SUPER_ADMIN),         -- provenance
  created_by_user_id uuid, created_by_admin_id uuid, -- plain UUIDs, no FK
  updated_by ..., version int, timestamps
  -- one business may carry two context layers (owner + super-admin); model
  -- as a `business_context` child table keyed (business_id, source) if both
  -- must coexist independently, mirroring gmb_business_context's single-row-
  -- per-owner design but split by source.

locations
  id, business_id (FK), name, address, area_served,
  google_review_url, is_active, timestamps

campaigns
  id, location_id (FK), name, type enum(RECEPTION|BILLING|STAFF|WHATSAPP|OTHER),
  public_token (unique, opaque, URL-safe),           -- the /r/<token> value
  google_review_url_override (nullable), is_active,
  qr_meta jsonb, timestamps

review_sessions                                       -- the Appointment/Order analog
  id, campaign_id (FK), session_token (unique, opaque),
  state enum(STARTED|RATED|SERVICE_SELECTED|ANSWERING|FEEDBACK|GENERATED|
             COPIED|HANDED_OFF|ABANDONED),
  rating smallint (nullable), route enum(GOOGLE|PRIVATE|null),
  device, referrer, ip_hash,                          -- hashed, not raw IP
  started_at, last_activity_at, completed_at, timestamps

session_answers
  id, session_id (FK), question_id (FK), service_id (FK, nullable),
  staff_id (FK, nullable), answer jsonb, answered_at

private_feedback
  id, session_id (FK, unique), business_id, location_id, campaign_id,
  rating, selected_services jsonb, staff_id (nullable), free_text,
  submitted_at, viewed_at (nullable), internal_status enum, internal_notes text

generated_reviews
  id, session_id (FK, unique), provider, model,
  prompt_inputs_snapshot jsonb,                       -- carry the facts
  generated_text, edited_text, status enum(GENERATED|EDITED|ACCEPTED|DISCARDED),
  prompt_tokens, completion_tokens, timestamps
```

Questionnaire engine (data-driven — **no `if niche == "salon"` anywhere**):

```
niches            id, name, slug, is_template, owner_business_id (null = global)
services          id, niche_id (FK), business_id (null = template), name, slug
question_sets     id, service_id (FK), name
questions         id, question_set_id (FK), prompt, kind enum(SINGLE|MULTI|TEXT|STAFF),
                  position, required
answer_options    id, question_id (FK), label, value, position
staff             id, business_id (FK), location_id (FK, nullable), name, is_active
```

Super Admin seeds global templates (`owner_business_id`/`business_id` NULL); a business clones/overrides into its own rows. Same "definition vs instance" idea `automation-service` uses for workflows.

### 3.4 Public API (Nginx `location /api/v1/r/`, no JWT, per-IP rate limits)

| Route | Emits | Notes |
|---|---|---|
| `GET /api/v1/r/{public_token}` | `review.page_viewed` | Resolve campaign; 404/410 if inactive. Returns branding + first step + questionnaire tree. |
| `POST /api/v1/r/{public_token}/sessions` | `review.session_started` | Returns `session_token`. Per-campaign + per-IP caps. |
| `PATCH /api/v1/r/sessions/{session_token}` | `review.rating_selected`, `review.service_selected`, `review.question_answered`, `review.questionnaire_completed` | Server owns the state machine; each transition is one event carrying `{business_id, location_id, campaign_id, session_id, rating}`. |
| `POST /api/v1/r/sessions/{session_token}/feedback` | `review.private_feedback_submitted` | The `1–3★` route. |
| `POST /api/v1/r/sessions/{session_token}/generate` | `review.generation_requested` / `.completed` / `.failed` | The `4–5★` route. RC-4. |
| `PATCH /api/v1/r/sessions/{session_token}/draft` | `review.draft_edited` | |
| `POST /api/v1/r/sessions/{session_token}/handoff` | `review.copy_clicked`, `review.google_redirect_clicked` | Lightweight beacons. Named **"redirect/open", never "published"** — we can't observe what happens on Google. |

Rating-based routing (`4–5★ → generate`, `1–3★ → private feedback`) is enforced **server-side** in the session state machine, not trusted from the client.

**Funnel integrity:** every funnel number in the owner dashboard is derived from **server-side `review_sessions` state transitions and the `review.*` domain events**, never from client beacons — same discipline as `analytics-service`'s "never business-critical" rule for client events. `copy_clicked` / `redirect_clicked` are the only genuinely client-observed steps and are labelled as best-effort.

**PII minimisation:** no name/email/phone collected by default. `free_text` is the only free-form field and is volunteered by the customer. Store `ip_hash`, never raw IP. Retention sweep worker (3.6).

### 3.5 Console API (Nginx `location /api/v1/review/`, creator JWT) & Super-Admin

- `/api/v1/review/businesses|locations|campaigns` CRUD; `/questionnaire/*` config; `/feedback` inbox (list, mark-viewed, internal notes/status); `/analytics/*` read (funnel, rating distribution, per-campaign / per-location / per-service / per-staff, date filters, conversion rates, trends).
- `/api/v1/review/campaigns/{id}/qr` returns the QR — **generate the PNG/SVG in-process from the public URL** (small dependency, no storage). Do **not** stand up a new MinIO bucket unless a concrete need appears.
- **Super Admin** operates through `admin-service`: RC exposes `/internal/businesses/{id}/context`, `/internal/templates/*` etc., guarded by `build_admin_service_auth_dependency`, **no public Nginx location**. admin-service proxies with its audit headers. `source=SUPER_ADMIN` + `created_by_admin_id` records provenance, exactly like `gmb_business_context.created_by_admin_id`.

### 3.6 Events, workers, analytics

- Register a `review.*` namespace in `shared-lib/sendlo_shared/event_bus/events.py` + `EVENT_REGISTRY` (additive). ~13 events matching the list in the requirements. Each carries facts (`business_id`, `location_id`, `campaign_id`, `session_id`, `rating`, `route`, `provider`/`model` for generation events), not bare ids.
- Publish via the **outbox pattern** (durable `review.outbox` row + a `review-event-publisher` worker) so no funnel event is lost — this is the `webhook-service`/`payment-service` reference, and funnel analytics depend on completeness.
- A second worker, `review-retention-sweeper`, applies the retention policy (delete/anonymise old sessions + feedback), modelled on `gmb-service`'s retention-compliance migration.
- **Analytics, staged:**
  - **RC-6 (owner dashboard):** built directly on RC's own `review_sessions` / `session_answers` / `private_feedback` tables + a small daily rollup table inside the `review` schema. Reliable, complete, transactional. This is the deliverable the business owner sees.
  - **In parallel:** `review.*` events flow onto `sendlo.events`, so `analytics-service` (and later `platform-analytics` for the Admin Panel) can consume them with **zero RC changes** when someone wants cross-product or platform-level review metrics. Follow the "add the event now, add the consuming rule later" note in `04-event-architecture.md` §4.

### 3.7 AI review generation (RC-4) — provider abstraction with an anti-corruption boundary

No AI infra exists. Locked decision (Part 0 #4): a **provider-abstracted client inside `review-service`**, not a shared "AI Gateway" yet (one consumer; the target-arch gateway is justified only once `gmb-service` Phase 3 + Flow AI nodes also need it) — **but built so the move to a shared AI service is painless.**

**Anti-corruption boundary (design this in RC-1's package layout even though RC-4 fills it):**

```
app/services/ai/
  port.py        # ReviewGenerator protocol: generate(inputs: ReviewGenerationInput) -> ReviewGenerationResult
  input.py       # ReviewGenerationInput / ...Result — plain dataclasses, no provider types
  providers/
    <provider>.py  # the ONLY file that imports a provider SDK
  factory.py     # picks the implementation from settings
```

- Provider-specific code (SDK imports, model names, request/response shapes, keys) lives **only** under `app/services/ai/providers/`. It must not leak into: review sessions, questionnaire logic, API handlers, database models, business context, or analytics. Those depend on the `ReviewGenerator` port and the plain input/result types only.
- RC-4 initially wires an internal provider client behind `factory.py`. Later, `factory.py` returns a client that calls the shared AI service instead — **no change anywhere outside `app/services/ai/`.**
- Inputs to the prompt: business context (both provenance layers merged, super-admin precedence per Part 0 #8) + niche + location + selected services + question answers + staff + customer's own words + rating.
- Persist `prompt_inputs_snapshot` + `generated_text` + `edited_text` + `model`/`provider`/tokens on `generated_reviews` for reproducibility and abuse review.
- Guardrails in the prompt **and** a cheap post-generation check: no invented specifics, no keyword stuffing, respect `avoid` / `forbidden` lists, length bounds.
- Meter generation calls (per-campaign + per-IP rate limit now; emit to `usage-service` later if it needs to count toward a plan).
- Provider choice, key management (`EncryptedString` + per-env key, same as `whatsapp-service`'s `TOKEN_ENCRYPTION_KEY`), and cost ceiling are an explicit decision to make before RC-4 starts.

### 3.8 Infra checklist for the new service (RC-1)

1. `infra/postgres/init-schemas.sql` — add `CREATE SCHEMA IF NOT EXISTS review;`
2. `review-service/` skeleton from the `whatsapp-service` layout; `core/config.py` extends `BaseServiceSettings` (`service_name`, `postgres_schema="review"`, AI + token-encryption settings); `models/base.py` = `build_base("review")`; `main.py` = thin `create_app()` wrapper.
3. `review-service/Dockerfile`, `.env.example`; `docker-compose.yml` — API service on `expose: 8000` + worker container(s) with `command:` + `x-worker-healthcheck`.
4. Port assignment: **8023** (next free; only matters for the dev override file).
5. `infra/nginx/conf.d/sendlo.conf` — `upstream review_service`; on the **existing catch-all vhost**: `location /api/v1/review` (authenticated console), `location = /review/health`, `/review/docs` + `/review/openapi.json`. **New `server { server_name sendlo.one; ... }` vhost** (Part 0 #3): `location /r/` and `location /api/v1/r/` → `review_service`, IP rate limits applied here. The catch-all vhost's existing locations are untouched. TLS still deferred (no cert wired platform-wide).
6. `.github/workflows/ci.yml` — add `review-service` to the `matrix.service` list. **Also add `whatsapp-service` while we're there** (pre-existing omission).
7. Alembic history under `review-service/alembic/`, env scoped to the `review` schema.

### 3.9 Compatibility statement (per AGENTS.md §11)

- **What exists / what breaks if wrong:** nothing existing is touched. Risk is confined to the new schema, new routes, new events, new Nginx blocks, new compose services.
- **Unchanged:** all 11 services, the response envelope, `/api/v1`, JWT shape, every existing event, every existing Nginx location, `infra/postgres/init-schemas.sql`'s existing lines.
- **Extended:** `EVENT_REGISTRY` (new `review.*` entries), `init-schemas.sql` (one new line), `docker-compose.yml`, `sendlo.conf`, CI matrix — all additive.
- **New:** `review` schema + `review-service` + its workers.
- **Rollback:** stop/remove the new containers, drop the `review` schema, revert the four additive infra edits. No data migration on any existing table, so rollback is clean.

---

## Part 4 — Decision log (resolved at RC-0 review)

All eight items are resolved — see **Part 0**. Summary: `review-service` / one service / `sendlo.one` vhost / in-service AI port with anti-corruption boundary / RC-owned analytics + outbox to analytics-service / no QR storage / no workspaces now / owner+admin business-context provenance with versioning.

Remaining sub-decisions deferred to their phase (not blockers for RC-1):

- **AI provider + key management + cost ceiling** — decide before RC-4 (keys via `EncryptedString` + per-env key, same as `whatsapp-service`'s `TOKEN_ENCRYPTION_KEY`).
- **`business_context` shape** — single row with `source` column vs child table keyed `(business_id, source)`. RC-1 picks the child-table form if owner and super-admin layers must be editable without clobbering each other (Part 0 #8 implies they must) + a version column + `active_version_id` pointer.
- **Retention policy specifics** (TTL on sessions/feedback) — `expires_at` on `review_sessions` ships in RC-1; **RC-7** ships redaction of aged sessions' customer content + published-outbox pruning via `review-retention-worker` (redaction-only — no session row is deleted). The numeric redaction/prune windows (90 / 14 days) are engineering defaults pending a stated business/legal retention policy.

RC-1 deliverable: `review-service` skeleton + Business/BusinessContext/Location/Campaign/Session models + opaque public token + campaign activation + public landing/session/rating endpoints + server-side rating state machine + IP rate limiting + `review.*` event vocabulary + outbox publisher + the infra wiring in §3.8 + tests against real infra — mirroring how `whatsapp-service` Phase 1A shipped. Stop after RC-1; return the implementation report + test results.
