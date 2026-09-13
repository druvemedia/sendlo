# Sendlo Common AI — Implementation Plan

**Status:** PLANNING ONLY — no phase below has been implemented. This document defines scope; it does not execute it.
**Baseline:** `main` @ `a46184d` (review-service alembic head `f6a2b8d43c91`; gmb-service alembic head `f2dabaa20990`; shared-lib last touched `5993b72`).
**Read first:** `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` — every decision below (library not service, single-owned provider config, no secret rename, no common DB, no new events) is justified there; this document only turns those decisions into scoped, sequential work.
**Companion:** `docs/AI_COMMON_PHASE_PROMPTS.md` — one ready-to-paste implementation prompt per phase below.

Global rules that apply to every phase:
- Inspect the real repository first; never trust this plan or the audit doc blindly if the code has moved on since `a46184d` — re-verify.
- Implement **only** the named phase's scope. Anything outside it is out of scope even if trivial or "obviously needed."
- Preserve the AI-1/RC-4/RC-2-AI locked behavior: exact timeout values (45s chain / 15s provider / 40s lock margin), the fallback matrix (§24 of the audit), the caps, the redaction discipline. A phase that changes any of these without an explicit, separately-approved decision has failed its acceptance criteria.
- Every phase ends with an implementation report and **STOP** for review — no phase silently starts the next one.
- One phase = one reviewable change set. No unrelated churn, no drive-by refactors, no lockfile changes beyond what the phase's own new dependency requires.

---

## AI-COMMON-0 — Audit / architecture lock

**Status: DELIVERED by this document set** (`docs/AI_COMMON_ARCHITECTURE_AUDIT.md`, this plan, and the phase prompts). No code was touched. `git status` was clean before and after.

- **Objective:** determine whether review-service's AI implementation should become a shared capability, and if so, what shape.
- **Scope:** documentation only.
- **Files affected:** three new docs under `docs/`. Nothing else.
- **Migration / API / event / deployment impact:** none.
- **Dependencies:** none.
- **Tests:** none (no code changed).
- **Acceptance criteria:** the three documents exist, are internally consistent, and are grounded in verified code inspection (not assumption) — met.
- **Rollback:** delete the three files; no other state to unwind.
- **Forbidden scope:** any code, schema, dependency, Docker, Nginx, CI, or env change — none made.

---

## AI-COMMON-1 — Common AI core/provider extraction

**Objective:** create `ai-lib/`, a new sibling package to `shared-lib`, containing the provider-neutral layer identified in the audit (§3.12/§5/§11) — verbatim behavior, zero consumer repointed yet, so this phase is incapable of changing review-service's runtime behavior by construction (nothing imports the new package during this phase).

**Exact scope (allowed):**
- New top-level directory `ai-lib/` with its own `pyproject.toml` (setuptools, package name e.g. `sendlo-ai`, importable as `sendlo_ai` — pick a name that doesn't collide with `sendlo_shared`), mirroring `shared-lib/pyproject.toml`'s shape (Python `>=3.13`, no unnecessary deps).
- New `ai-lib/sendlo_ai/` package containing, copied and lightly generalized from `review-service/app/services/ai/`:
  - `providers/base.py` → `ProviderAdapter` (ABC), `AdapterResult` (dataclass) — copy verbatim, no behavior change.
  - `providers/openai_adapter.py`, `providers/gemini_adapter.py` (including the xAI adapter, which subclasses `OpenAIAdapter`) — copy verbatim. These already take `api_key`/`model` as constructor args, not review-service `Settings`, per the audit's finding — confirm this at implementation time; if any adapter secretly imports review-service's `core.config`, that import must be removed and the value passed in explicitly instead.
  - `router.py` → `ProviderRouter`, `ProviderPlan` — copy verbatim. Constructor must take `per_provider_seconds`/`chain_seconds` as explicit arguments (confirm it already does; if it reads from review-service `Settings` anywhere, that must be removed).
  - `errors.py` → `AIErrorKind`, `ProviderError`, `AIOutputRejected` — copy verbatim.
  - **New** (does not exist verbatim in review-service today — this is the one piece of actual design work in this phase): `provider_config.py` defining `ProviderConfigEntry` (plain dataclass: `provider: str, model: str, enabled: bool, priority: int, api_key: str`) and generalized `has_usable_provider(entries: list[ProviderConfigEntry]) -> bool` / `build_router(entries: list[ProviderConfigEntry], *, per_provider_seconds: float, chain_seconds: float, adapter_factory) -> ProviderRouter` functions — a Settings-decoupled equivalent of review-service's `provider_factory.py`. `adapter_factory` should be an injectable callable (provider name → adapter instance) so `ai-lib` doesn't hardcode which three providers exist forever, while shipping OpenAI/Gemini/xAI factories as the default.
- `ai-lib/tests/` — port `test_ai_provider_adapters.py`, `test_ai_router.py`, and a new test proving `build_router`/`has_usable_provider` produce identical `ProviderRouter` plans to what review-service's current `Settings`-coupled `provider_factory.py` would produce for the same inputs (the equivalence proof called for in the audit's Risk #1).
- `.github/workflows/ci.yml`: add one new job `ai-lib-tests`, copied from the shape of the existing `shared-lib-tests` job (no Postgres/MinIO needed — `ai-lib` has no DB).

**Explicitly NOT in scope:**
- Do not touch `review-service/app/services/ai/` at all — no imports change, nothing is deleted. review-service's behavior must be provably identical because nothing about it changed.
- Do not touch `gmb-service`.
- Do not touch `shared-lib`.
- Do not add `ai-lib` to any service's `requirements.txt` or Dockerfile yet.
- Do not add real API-key values anywhere; tests use fake adapters exactly as review-service's existing suite does.

**Migration:** none. **API impact:** none. **Event impact:** none. **Deployment impact:** one new CI job only; no Dockerfile/compose change (no service consumes `ai-lib` yet, so no image needs it).

**Dependencies:** `ai-lib`'s `pyproject.toml` should declare `openai` and `google-genai` (the same versions review-service currently pins) as its own dependencies, since the adapters need them — but no other service's `requirements.txt` changes in this phase.

**Tests:** `ai-lib`'s new suite must be green; review-service's full existing suite must be green and **byte-identical to before this phase** (it wasn't touched, so this is a trivial but required check — proves nothing leaked into review-service accidentally).

**Acceptance criteria:**
- `ai-lib` installs cleanly (`pip install -e ai-lib`) in isolation.
- `ai-lib`'s own test suite passes with zero real network calls.
- The equivalence test (new `ProviderConfigEntry`-based `build_router` vs. review-service's current `Settings`-based path) passes.
- `git diff --stat` shows changes only under `ai-lib/`, `.github/workflows/ci.yml`, and (if needed) a root `.gitignore` entry for `ai-lib`'s build artifacts — nothing under `review-service/`, `gmb-service/`, or `shared-lib/`.
- review-service's full test suite still passes, unmodified.

**Rollback:** delete `ai-lib/` and the new CI job. Nothing else references it yet, so this is a clean revert.

**Forbidden scope:** repointing any consumer (that's AI-COMMON-2/3), any schema change, any secret rename, any provider-config data change.

---

## AI-COMMON-2 — Review Service migration to common AI

**Objective:** make review-service consume `ai-lib` for the provider-neutral layer, delete the now-duplicated code, and prove — via the full existing test suite plus the new equivalence checks — that AI-1/RC-4/RC-2-AI behavior is byte-for-byte preserved.

**Exact scope (allowed):**
- `review-service/requirements.txt`: add `-e ../ai-lib` (same convention as the existing `-e ../shared-lib` line).
- `review-service/Dockerfile`: add `COPY ai-lib /ai-lib` (mirroring the existing `COPY shared-lib /shared-lib` line) and ensure the build context / install order matches how `shared-lib` is already handled.
- `review-service/app/services/ai/factory.py`, `provider_factory.py`, `router_generators.py`: change imports from local `providers/*`, `router.py`, `errors.py` to `sendlo_ai.*`. `provider_factory.py`'s `api_key_for()`/`build_router()` logic is rewritten to construct `ProviderConfigEntry` objects (from `settings` + DB config rows, exactly as today's inputs) and call `sendlo_ai.build_router(...)` — the call site changes, the *inputs* (which providers, which keys, which priorities) do not.
- `review-service/app/services/ai_provider_config_service.py`, `models/ai_provider_config.py`, `repositories/ai_provider_config_repository.py`, `api/v1/internal/ai_providers.py`: **unchanged** — these are review-specific data/API, not part of `ai-lib` (per the audit's §9 decision to keep config single-owned, not move the table).
- Delete `review-service/app/services/ai/providers/base.py`, `openai_adapter.py`, `gemini_adapter.py`, `router.py`, `errors.py` (now living in `ai-lib`) — but only after every import is repointed and the full suite is green with the new imports; never delete-then-fix.
- `review-service/tests/test_ai_provider_adapters.py`, `test_ai_router.py`, `test_ai_provider_factory.py`: either delete (now duplicated by `ai-lib`'s own suite) or keep as thin integration smoke tests importing from `sendlo_ai` — decide based on whether review-service wants its own regression net independent of `ai-lib`'s suite; document the choice in the implementation report either way.
- `review-service/app/services/ai/port.py`, `input.py`, `questionnaire_port.py`, `questionnaire_input.py`, `prompts.py`, `review_validation.py`, `router_generators.py` — **unchanged in behavior**, only their internal imports of `errors.AIErrorKind`/etc. move to `sendlo_ai`.

**Explicitly NOT in scope:**
- No change to `ReviewGenerationService`, `QuestionnaireDraftService`, their public method signatures, their Redis lock, their rate limiting, their persistence, or any API endpoint/schema.
- No change to the 45s/15s/40s timeout values, the fallback matrix, the validation caps, or the redaction logic.
- No change to `gmb-service` or `shared-lib`.
- No change to the provider-config table, its migration, or its internal API route/path (the neutral `/internal/ai/providers` alias is AI-COMMON-5's scope, not this phase's).
- No secret rename.

**Migration:** none — zero schema change.

**API impact:** none — OpenAPI surface must be byte-identical before/after (assert this explicitly in the implementation report, e.g. by diffing the generated OpenAPI JSON).

**Event impact:** none.

**Deployment impact:** review-service's Dockerfile gains one `COPY` line and its build now depends on `ai-lib/` being present in the build context (already true for `shared-lib`, so the repo-root-as-build-context convention already supports this — confirm, don't assume).

**Dependencies:** review-service's `requirements.txt` gains `-e ../ai-lib`; its existing `openai`/`google-genai` pins can be removed if `ai-lib`'s own `pyproject.toml` brings them transitively — verify this actually resolves cleanly in the CI install step (`ci.yml`'s per-service `pip install -r requirements.txt` from inside the service directory) before deleting the direct pins.

**Tests:** the entire existing review-service suite (well over 200 tests as of `docs/REVIEW_COLLECTOR_RC0_AUDIT.md`'s last count) must pass with **no assertion changes**, only import-path diffs where files reference moved modules. This is the primary regression gate for the whole AI-COMMON initiative — if this phase's tests need their assertions changed (not just imports), behavior drifted and the phase has failed.

**Acceptance criteria:**
- Full review-service test suite green.
- OpenAPI diff empty.
- `docker compose config` valid; `review-service` image builds successfully with the new `COPY` line.
- No file remains in `review-service/app/services/ai/` that duplicates something now in `ai-lib` (verified by `grep`/`diff` against `ai-lib`'s contents — zero duplicate class/function definitions).
- Migration roundtrip check: N/A (no migration in this phase), but run it anyway as a smoke test that nothing accidentally touched `alembic/`.

**Rollback:** revert the `requirements.txt`/Dockerfile/import changes; restore the deleted files from git history. Since this is one commit/PR, a straight `git revert` is sufficient.

**Forbidden scope:** GMB (AI-COMMON-3/4), provider-config cross-service exposure (AI-COMMON-5), any behavior change to caps/timeouts/validation.

---

## AI-COMMON-3 — GMB review-reply AI

**Objective:** give gmb-service its first-ever AI capability — owner-triggered Google-review reply generation — built from a genuine clean slate (per the audit's §4 finding of zero existing AI code in gmb-service), consuming `ai-lib` directly, following review-service's proven pattern without copying its review-specific concerns.

**Exact scope (allowed):**
- `gmb-service/requirements.txt`: add `-e ../ai-lib`.
- `gmb-service/Dockerfile`: add `COPY ai-lib /ai-lib`.
- `gmb-service/app/core/config.py`: add gmb-service's own provider secret settings (e.g. `GMB_OPENAI_API_KEY`, `GMB_GEMINI_API_KEY`, `GMB_XAI_API_KEY` — names TBD at implementation time per the audit's §10 decision not to force a shared naming convention, but must not reuse `REVIEW_*` names) plus timeout/cap settings following review-service's naming pattern (e.g. `GMB_REPLY_AI_PROVIDER_TIMEOUT_SECONDS=15.0`, `GMB_REPLY_AI_CHAIN_TIMEOUT_SECONDS=45.0`, or a documented justification if GMB's use case warrants different defaults per the audit's §20 note that this is *allowed*, not required).
- New `gmb-service/app/services/ai/` package (mirroring review-service's package layout, minus everything that moved to `ai-lib`): `port.py` (`GMBReviewReplyGenerator` Protocol), `input.py` (`GMBReplyGenerationInput`/`Result` frozen dataclasses — fields per the audit §13 conceptual list: review text, rating, business name, location, niche/category if modeled, services if modeled, business context fields, tone override), `prompts.py` (GMB-owned prompt construction), `reply_validation.py` (length/tone/no-invented-facts/no-unsupported-claims/no-inappropriate-content/no-keyword-stuffing — same *shape* as review-service's `review_validation.py`, GMB's own grounding corpus), `router_generators.py` (thin `RouterGMBReplyGenerator` wrapping `sendlo_ai.ProviderRouter`, following `RouterReviewGenerator`'s exact shape), `factory.py` (provider selection — either a `template` stub mode first, mirroring how review-service itself shipped RC-1 with `NotImplementedError` before real providers, or real providers from day one — decide and document).
- New `GMBReplyGenerationService` (`gmb-service/app/services/`) — owns: Redis lock (new key, e.g. `gmb-reply-gen:{review_id}`, same TTL-margin pattern as review-service's `review-gen:{session_id}`), rate limiting, input construction from `GmbReview` + `GmbBusinessContext`, persistence, cap enforcement (define GMB's own caps — e.g. max attempts per review — analogous to but independently valued from `REVIEW_AI_MAX_*`).
- New migration: a `gmb_reply_generation_attempts` table (or the name chosen per the audit's Open Decision D3), additive, mirroring `generated_reviews`' append-only-attempt-with-`is_current` shape: attempt/status/error_kind/provider/model/tokens/input_hash/redacted input_snapshot/generated_text/edited_text/timestamps. Also wire `GmbReview.reply_state` transitions (`DISCOVERED → GENERATING → ...`) if the state machine is part of this phase's scope — decide and document; if deferred, `reply_state` stays `DISCOVERED`-only in this phase and the attempt table alone tracks generation status.
- New API endpoint(s) under `gmb-service/app/api/v1/` for triggering generation and reading the current draft reply — **generation and persistence only, no publishing to Google** (publishing is explicitly out of scope, per the original audit prompt's Google-API-integration exclusion).
- New tests: `test_gmb_reply_generator.py`-equivalent suite (unit, fake adapters), `test_gmb_reply_generation_service.py` (integration, real test DB) — same layered shape as review-service's `test_ai_router_generators.py` + `test_review_generation_service.py`.

**Explicitly NOT in scope:**
- No Google Business Profile API call to actually publish a reply — this phase generates and persists a draft only.
- No change to review-service or `ai-lib`'s existing code (only new gmb-service files consume `ai-lib`, unchanged).
- No cross-service call to review-service's provider-config table yet (that's AI-COMMON-5) — this phase's provider chain, if real providers are used, is configured locally in gmb-service (its own env vars, and either a hardcoded/template chain or a minimal local equivalent — do not build a second full admin-API-backed config table in this phase unless AI-COMMON-5 is pulled forward; default to `template` mode if undecided, exactly as review-service itself originally shipped).
- No new event unless `EVENT_REGISTRY` already needs one for this feature to be useful downstream — if added, must be content-free, additive, following the exact convention of `review.review_generated`.

**Migration:** new, additive GMB migration (the reply-attempts table). No destructive change to existing GMB tables. `base→head→base→head` roundtrip must be verified clean.

**API impact:** new endpoints only, additive to gmb-service's OpenAPI surface. No change to existing GMB endpoints (OAuth, locations, reviews, automation settings, business context).

**Event impact:** none required by this phase; optional, additive, content-free if the implementer determines a consumer needs it (document the decision either way).

**Deployment impact:** gmb-service's Dockerfile/requirements gain the same `ai-lib` lines review-service already has; new env vars added to `gmb-service/.env.example` (never to the root `.env.example`, per the audit's §10 finding that AI config belongs in each service's own env file).

**Dependencies:** `openai`/`google-genai` become transitive via `ai-lib`, or direct pins in `gmb-service/requirements.txt` if `ai-lib`'s packaging doesn't pull them automatically — verify against how AI-COMMON-2 resolved the same question for review-service.

**Tests:** full new GMB reply-generation test suite green; full existing GMB test suite (OAuth/discovery/review-sync — untouched) stays green, unmodified.

**Acceptance criteria:**
- New migration roundtrips cleanly.
- New endpoints documented, tested, gated by GMB's existing owner-JWT auth (no new auth mechanism invented).
- Redacted persistence proven by test (no verbatim third-party review text or business-context text leaks into logs — mirroring review-service's smoke-suite assertion).
- Existing GMB suite (OAuth/locations/reviews/automation) unaffected — run it and confirm zero regressions.
- `docker compose config` valid; gmb-service image builds with the new `ai-lib` dependency.

**Rollback:** the migration's `downgrade()` must cleanly drop the new table (with the same "refuse if data exists" guard pattern review-service uses for its own AI tables, if any attempts have been recorded); revert the code changes; remove the new env vars from `.env.example` (real deployed secrets, if any were provisioned, are an ops action outside this repo change).

**Forbidden scope:** Google Business Profile publishing integration, GMB post generation (AI-COMMON-4), cross-service provider-config reads (AI-COMMON-5), any change to review-service.

---

## AI-COMMON-4 — GMB post AI

**Objective:** add Google Business Profile post generation, same architectural shape as AI-COMMON-3, structured output this time (post text, CTA, optional title, post type/category, optional offer/event data).

**Exact scope (allowed):**
- New `GMBPostGenerator` port/input/output dataclasses, `prompts.py` addition, `post_validation.py` (policy/length/CTA-validity checks), `RouterGMBPostGenerator` wrapper — same package (`gmb-service/app/services/ai/`) established in AI-COMMON-3, extended, not duplicated.
- **Before finalizing the output schema**, verify Google's current Business Profile posting API's actual accepted fields/CTA set/post-type taxonomy (per the original audit's explicit instruction not to assume fields the API can't support) — this verification is part of this phase's required work, not an assumption carried over from the audit doc's placeholder list.
- New `GMBPostGenerationService`, new migration (`gmb_post_generation_attempts` or per Open Decision D3's naming resolution), new endpoints (generate/list/get a draft post — **no publishing to Google**, same boundary as AI-COMMON-3).
- New tests, same layered shape as AI-COMMON-3.

**Explicitly NOT in scope:**
- No Google API integration to actually publish a post.
- No change to review-service, `ai-lib`, or AI-COMMON-3's reply-generation code.
- No full "GMB posts product" design (scheduling, calendars, approval workflows) — generation + persistence of a draft only, matching the original audit's scope boundary.

**Migration:** new, additive. **API impact:** new endpoints only. **Event impact:** none required, optional/additive if justified. **Deployment impact:** none beyond what AI-COMMON-3 already established (no new dependency category). **Tests:** new suite green; AI-COMMON-3's and GMB's pre-existing suites unaffected.

**Acceptance criteria:** same shape as AI-COMMON-3's, applied to posts; plus explicit sign-off that the output schema was checked against Google's actual current API documentation, not assumed.

**Rollback:** same pattern as AI-COMMON-3.

**Forbidden scope:** Google API publishing, any change outside `gmb-service`.

---

## AI-COMMON-5 — Provider configuration / admin integration

**Objective:** make the single-owned provider chain (review-service's `ai_provider_configs`, per the audit's §9 decision) readable by gmb-service, without duplicating the table or coupling GMB's generation hot path to review-service's uptime.

**Exact scope (allowed):**
- `review-service/app/api/v1/internal/ai_providers.py`: mount a second, neutral route alias (e.g. `GET /api/v1/internal/ai/providers`) served by the **same** handler/service/table as the existing `GET /api/v1/internal/review/ai/providers` — additive, the old path stays for backward compatibility with `admin-service`'s existing proxy client.
- `shared-lib`'s peer-service credential mechanism (already documented as existing, per the audit's §9/§22 findings — confirm its exact current shape in `sendlo_shared/security/service_credential.py` before use, don't assume) is used to authenticate gmb-service's calls to this route — a non-admin, service-to-service read, distinct from the `ADMIN_SERVICE_CREDENTIAL` admin-initiated pattern.
- `gmb-service/app/services/ai/` gains a small provider-config client + in-process cache (TTL per Open Decision D2, default 60s if undecided) with a last-known-good fallback on fetch failure, feeding `GMBReviewReplyGenerator`'s/`GMBPostGenerator`'s factory functions instead of (or in addition to, if AI-COMMON-3/4 shipped in `template` mode) GMB's local env-only config.
- If `admin-service`'s Super Admin UI needs to manage this chain under a GMB-facing label/screen, extend `admin-service/app/clients/review_service_client.py`'s existing `get_ai_providers`/`replace_ai_providers` usage — the underlying route/table doesn't change, only which screen calls it.

**Explicitly NOT in scope:**
- No new table, no duplicated migration in gmb-service for provider config.
- No change to the provider-config data model (still `provider/model/enabled/priority`, no `is_default`).
- No per-business or per-service provider config — one global chain remains the invariant.
- No change to AI-COMMON-1/2/3/4's already-shipped behavior.

**Migration:** none (no schema change — same table, new route alias only).

**API impact:** new additive internal route alias on review-service. No public API change.

**Event impact:** none.

**Deployment impact:** none beyond whatever env var gmb-service needs to know review-service's internal base URL and its peer-service credential (likely already exists as a pattern elsewhere in gmb-service's `.env.example`, e.g. `ADMIN_SERVICE_CREDENTIAL` is already declared there unused per the audit's finding — verify whether a peer-service credential var already exists or needs to be added).

**Tests:** a test that proves the cache/fallback behavior — kill the peer connection mid-test and assert gmb-service continues generating using its last cached chain (the explicit mitigation for the audit's Risk #3); a test proving the neutral route alias and the existing `review`-prefixed route return identical data.

**Acceptance criteria:** cache/fallback test passes; existing `admin-service` proxy behavior unaffected (its calls still hit the original path, unchanged); GMB's generation continues to function through a simulated review-service outage using cached config.

**Rollback:** remove the route alias and GMB's client/cache code; GMB falls back to whatever local config mode AI-COMMON-3/4 shipped with.

**Forbidden scope:** any change to the config data shape, any per-service duplication of the table, any change to review-service's existing `/internal/review/ai/providers` route's behavior (only a new alias is added).

---

## AI-COMMON-6 — Cross-service security/performance testing

**Objective:** verify, end-to-end and across both services, the privacy/observability/timeout guarantees the audit requires, not just per-service unit tests.

**Exact scope (allowed):**
- A test/verification pass (not new product code) confirming: no prompt/review-text/customer-text/API-key ever appears in logs across both services (extend review-service's existing smoke-suite-style assertion to gmb-service's new AI paths); the 45s/15s-shaped deadlines are actually enforced under load/latency injection for GMB's new paths, not just asserted in unit tests with fake adapters; the redacted-snapshot discipline holds for GMB's persistence exactly as it does for review-service's.
- Load/latency characterization of the in-process-library choice (§8 of the audit) — confirm no unexpected contention (e.g., the Redis lock patterns for review-gen and GMB-reply-gen don't collide, since they use disjoint key prefixes) under concurrent review + GMB generation traffic.
- Documented results — this phase produces a short verification report, not new architecture.

**Explicitly NOT in scope:** any new feature, any schema change, any behavior change discovered to be "improvable" — file those as follow-up decisions, don't fix them inline in a verification phase.

**Migration / API / event / deployment impact:** none.

**Tests:** the verification checks themselves are the deliverable; if any fail, that's a defect report against the relevant earlier phase, handled as its own fix, not folded into this phase's scope silently.

**Acceptance criteria:** a written verification report confirming each of the above checks, with pass/fail per check.

**Rollback:** N/A — no code changed.

**Forbidden scope:** implementing fixes for anything this phase finds broken — report and stop; fixing is a separate, explicitly scoped follow-up.

---

## AI-COMMON-7 — Production verification

**Objective:** confirm the shipped state in a production-equivalent environment before calling the Common AI initiative complete.

**Exact scope (allowed):** deploy verification only — confirm `ai-lib` installs correctly in the actual deployment pipeline (not just local `pip install -e`), confirm both services' `/health` endpoints report `ai_generation` correctly (config-presence only, no real provider call, per the audit's §21), confirm the provider-config neutral route alias is reachable from gmb-service's actual network position, confirm no secret ended up logged or persisted anywhere across the full stack.

**Explicitly NOT in scope:** any code change. This is a checklist-and-report phase.

**Acceptance criteria:** a written go/no-go report. **Rollback:** N/A. **Forbidden scope:** any implementation work.
