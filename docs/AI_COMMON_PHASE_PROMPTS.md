# Sendlo Common AI — Phase Implementation Prompts

**Status:** DOCUMENTATION ONLY — these prompts are not to be executed as part of this audit phase.
**Baseline:** `main` @ `a46184d` (review-service alembic head `f6a2b8d43c91`; gmb-service alembic head `f2dabaa20990`; shared-lib `5993b72`).
**Read first:** `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` and `docs/AI_COMMON_IMPLEMENTATION_PLAN.md`.

Each prompt below is **ready to paste** into a fresh Claude / Codex session to execute
**one** phase. They follow the established Sendlo workflow:
**inspect → audit → implement the approved phase only → verify → report → stop.**

Global rules baked into every prompt:
- Inspect the real repository first; never trust a prior report or these docs blindly — re-verify against the current `main` HEAD, which may have moved since `a46184d`.
- Implement **only** the named phase's scope. Anything outside it is out of scope even if trivial.
- Preserve existing Review Collector contracts: the 45s chain / 15s provider / 40s lock-margin timeouts, the fallback matrix, validation caps, redaction discipline, OpenAPI surface, event contracts. Any phase whose scope would require changing one of these must stop and report instead of implementing it.
- Migration verification (`base→head→base→head` roundtrip) is required for any phase that adds a migration.
- Security verification (no secret/prompt/customer-text leakage into logs, responses, or persisted snapshots) is required for any phase touching AI input/output.
- Regression testing of the full existing suite for every service touched is part of "done," not optional.
- Keep git clean: one phase = one reviewable change set; no unrelated churn.
- End with an implementation report and **STOP** for review. Do not start the next phase.

---

## AI-COMMON-0 — Audit + architecture lock *(already delivered by this doc set)*

```
ROLE: Platform architect. Phase AI-COMMON-0 of the Sendlo Common AI initiative.

BASELINE: sendlo-backend main @ a46184d. review-service has a full, working,
AI-1-locked AI implementation (port/adapter/router, OpenAI+Gemini+xAI, DB-backed
admin-controlled provider chain). gmb-service has zero AI code. shared-lib has
zero AI code.

OBJECTIVE: Produce (do NOT implement anything) three documents:
  docs/AI_COMMON_ARCHITECTURE_AUDIT.md
  docs/AI_COMMON_IMPLEMENTATION_PLAN.md
  docs/AI_COMMON_PHASE_PROMPTS.md

ALLOWED: reading any repo; creating ONLY those three docs.
PROHIBITED: any source, schema, dependency, Docker, Nginx, CI, or env change.
No new ai-service, no shared-lib change, no review-service change, no gmb-service
change.

REQUIRED WORK:
 1. Inspect review-service/app/services/ai/** (ports, dataclasses, router,
    adapters, error taxonomy, timeouts, persistence, Redis lock, health, admin
    API, tests) against the actual code — quote it, invent nothing.
 2. Inspect gmb-service fully to confirm whether any AI code exists (do not
    assume from docs/comments).
 3. Inspect shared-lib, docker-compose*, .env.example, secrets/, infra/nginx,
    .github/workflows/ci.yml, AGENTS.md for the platform's existing
    cross-cutting-code conventions (how shared-lib is packaged/installed,
    internal-service auth pattern, secret handling).
 4. Determine the shared vs domain-specific boundary; evaluate standalone
    ai-service vs internal library vs shared-lib vs status-quo-plus-internal-API
    vs hybrid; recommend one with justification tied to this repo's actual
    scale/CI/deployment maturity.
 5. Design the provider-neutral contract, provider-configuration ownership,
    and secret-handling recommendation without renaming/moving secrets yet.
 6. Produce a phased implementation plan (AI-COMMON-1..7) and a ready-to-paste
    prompt per phase.

VERIFY: docs internally consistent; every code claim traceable to a real
file/line; git shows only the three new docs.

STOP after the documents. Do NOT begin AI-COMMON-1.
```

---

## AI-COMMON-1 — Common AI core/provider extraction

```
ROLE: Senior backend engineer. Phase AI-COMMON-1 of the Sendlo Common AI
initiative. Do ONLY this phase. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD> — verify with `git log -1`.
Full context + rationale: docs/AI_COMMON_ARCHITECTURE_AUDIT.md (§3, §5, §7,
§11) and docs/AI_COMMON_IMPLEMENTATION_PLAN.md (AI-COMMON-1 section).

INSPECT FIRST (write findings into your report):
 - Re-read review-service/app/services/ai/providers/base.py, openai_adapter.py,
   gemini_adapter.py, router.py, errors.py, provider_factory.py in full.
   Confirm they still match the audit doc's description — if the code has
   moved on since the audit, note every discrepancy before writing new code.
 - Confirm shared-lib/pyproject.toml's exact shape (Python version, build
   backend) to mirror for ai-lib's own pyproject.toml.
 - Confirm the exact `-e ../shared-lib` / `COPY shared-lib /shared-lib`
   pattern in review-service/requirements.txt and Dockerfile, and how
   .github/workflows/ci.yml's shared-lib-tests job is defined, to mirror both
   for ai-lib.

OBJECTIVE: create a new sibling package `ai-lib/` containing the
provider-neutral layer (adapters, router, error taxonomy, a new
Settings-decoupled provider-selection helper), with ZERO consumer repointed
yet — review-service's app/services/ai/ is NOT touched in this phase, so its
behavior cannot change by construction.

ALLOWED SCOPE (exactly):
 A. NEW ai-lib/pyproject.toml, ai-lib/sendlo_ai/{__init__.py, providers/base.py,
    providers/openai_adapter.py, providers/gemini_adapter.py, router.py,
    errors.py, provider_config.py} — providers/router/errors are behavior-
    preserving copies of review-service's current files (remove any accidental
    import of review-service's own Settings/config module if present —
    everything must take explicit constructor arguments instead).
    provider_config.py is NEW code: a ProviderConfigEntry dataclass
    (provider, model, enabled, priority, api_key) and generalized
    has_usable_provider()/build_router() functions equivalent to
    review-service's current api_key_for()/build_router() but not coupled to
    review-service's Settings class.
 B. NEW ai-lib/tests/ — port test_ai_provider_adapters.py and test_ai_router.py
    behavior (fake adapters, zero real network calls), PLUS a new test proving
    the new build_router()/has_usable_provider() produce an identical
    ProviderRouter plan to what review-service's current Settings-based path
    produces for the same underlying provider/model/enabled/priority/key data
    (this is the equivalence proof required before AI-COMMON-2 can safely
    repoint anything).
 C. .github/workflows/ci.yml: ONE new job `ai-lib-tests`, mirroring the shape
    of the existing shared-lib-tests job (no Postgres/MinIO needed).

PROHIBITED:
 - Any change under review-service/, gmb-service/, or shared-lib/.
 - Adding ai-lib to any service's requirements.txt or Dockerfile.
 - Any real API key, any network call in tests.
 - Any change to the 45s/15s timeout values, fallback matrix, or error
   taxonomy semantics — copy them, don't "improve" them.

VERIFY:
 - `pip install -e ai-lib` succeeds in isolation.
 - ai-lib's test suite is green, zero real network calls.
 - The equivalence test passes.
 - `git diff --stat` touches ONLY ai-lib/ and .github/workflows/ci.yml.
 - review-service's full existing test suite is still green and UNMODIFIED
   (prove nothing under review-service/ changed: `git diff --stat -- review-service`
   is empty).

REPORT: files created, test results (ai-lib's new suite + review-service's
untouched suite), the equivalence-test result, confirmation of zero behavior
change (nothing consumes ai-lib yet), git status.

STOP after this phase. Do NOT begin AI-COMMON-2.
```

---

## AI-COMMON-2 — Review Service migration to common AI

```
ROLE: Senior backend engineer. Phase AI-COMMON-2 of the Sendlo Common AI
initiative. Do ONLY this phase. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1's ai-lib/
already merged. Verify with `git log -1` and confirm ai-lib/ exists and its
own test suite is green before starting.
Full context: docs/AI_COMMON_ARCHITECTURE_AUDIT.md §7/§9/§12,
docs/AI_COMMON_IMPLEMENTATION_PLAN.md (AI-COMMON-2 section).

INSPECT FIRST:
 - Confirm ai-lib/'s current public API (ProviderAdapter, AdapterResult,
   OpenAIAdapter, GeminiAdapter, ProviderRouter, ProviderPlan, AIErrorKind,
   ProviderError, AIOutputRejected, ProviderConfigEntry, has_usable_provider,
   build_router) matches what AI-COMMON-1 shipped — read the actual code, not
   this prompt's memory of it.
 - Re-read review-service/app/services/ai/factory.py, provider_factory.py,
   router_generators.py, and every test file under review-service/tests/ whose
   name starts with test_ai_ or test_review_generation_service /
   test_questionnaire_draft_service — these are your regression gate.
 - Confirm the exact current review-service test count (so you can prove
   nothing was silently skipped/deleted).

OBJECTIVE: repoint review-service onto ai-lib for the provider-neutral layer;
delete the now-duplicated local copies; prove zero behavior change via the
full existing test suite passing with import-path-only diffs.

ALLOWED SCOPE (exactly):
 A. review-service/requirements.txt: add `-e ../ai-lib`.
 B. review-service/Dockerfile: add `COPY ai-lib /ai-lib` (mirror the existing
    shared-lib COPY line's placement/order).
 C. review-service/app/services/ai/factory.py, provider_factory.py,
    router_generators.py: change imports to sendlo_ai.*; rewrite
    provider_factory.py's provider-selection logic to build ProviderConfigEntry
    objects from settings + DB rows and call sendlo_ai.build_router(...) /
    has_usable_provider(...) — the INPUTS (which providers, keys, priorities)
    must be unchanged, only the call shape changes.
 D. Delete review-service/app/services/ai/providers/base.py, openai_adapter.py,
    gemini_adapter.py, router.py, errors.py — ONLY after every import above is
    repointed and the full suite is green.
 E. Update internal imports in port.py, input.py, questionnaire_port.py,
    questionnaire_input.py, prompts.py, review_validation.py,
    router_generators.py that reference the deleted files' symbols
    (e.g. AIErrorKind) to import from sendlo_ai instead.
 F. review-service/tests/test_ai_provider_adapters.py, test_ai_router.py,
    test_ai_provider_factory.py: EITHER delete (now covered by ai-lib's own
    suite) OR keep as thin smoke tests importing from sendlo_ai — pick one,
    document the choice and why in your report.

PROHIBITED:
 - Any change to ReviewGenerationService's or QuestionnaireDraftService's
   public method signatures, Redis lock key/TTL, rate limiting, persistence
   fields, or any API endpoint/schema.
 - Any change to the 45s/15s/40s timeout values, fallback matrix, validation
   caps, or redaction logic.
 - Any change to models/ai_provider_config.py, its repository, its service,
   or api/v1/internal/ai_providers.py's route path (config stays single-owned
   in review-service exactly as today — this is NOT the phase that exposes it
   to other services).
 - Any change under gmb-service/ or shared-lib/.
 - Any secret rename.

VERIFY:
 - Full review-service test suite green (report exact before/after test
   counts — a drop in count without an explicit documented reason is a
   failure of this phase).
 - OpenAPI diff empty: generate the OpenAPI JSON before and after, diff them,
   confirm zero difference.
 - `docker compose config` valid; review-service image builds successfully.
 - No duplicate class/function definitions remain between
   review-service/app/services/ai/ and ai-lib/sendlo_ai/ (grep/diff check).
 - Migration state unchanged (no new revision file; `alembic current` matches
   the pre-phase head).

REPORT: exact test counts before/after, OpenAPI diff result (must be empty),
which files were deleted, the decision on the F) test files and why, git
status, confirmation zero behavior changed.

STOP after this phase. Do NOT begin AI-COMMON-3.
```

---

## AI-COMMON-3 — GMB review-reply AI

```
ROLE: Senior backend engineer. Phase AI-COMMON-3 of the Sendlo Common AI
initiative. Do ONLY this phase. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1/2 merged
(ai-lib exists, review-service consumes it). Verify with `git log -1`.
Full context: docs/AI_COMMON_ARCHITECTURE_AUDIT.md §4, §13, §22,
docs/AI_COMMON_IMPLEMENTATION_PLAN.md (AI-COMMON-3 section).

INSPECT FIRST:
 - Confirm gmb-service still has zero AI code (re-verify the audit's finding
   against current HEAD — do not assume it's unchanged).
 - Read gmb-service/app/models/gmb_review.py, business_context.py,
   automation_settings.py in full — these are your input/gate sources.
 - Read gmb-service/app/core/config.py in full to see the exact current
   settings shape to extend consistently.
 - Read review-service/app/services/review_generation_service.py in full as
   the reference pattern for: Redis lock shape, input-hash/redacted-snapshot
   construction, cap enforcement, failure-to-FAILED-row handling — you are
   replicating this PATTERN in gmb-service, not copying review-specific code.
 - Confirm ai-lib's current public API (see AI-COMMON-2's inspection notes).

OBJECTIVE: give gmb-service its first AI capability — owner-triggered
Google-review reply DRAFT generation (generation + persistence only, NO
publishing to Google in this phase).

ALLOWED SCOPE (exactly):
 A. gmb-service/requirements.txt + Dockerfile: add ai-lib the same way
    review-service does.
 B. gmb-service/app/core/config.py: new settings for gmb-service's OWN
    provider secrets (distinct names, e.g. GMB_OPENAI_API_KEY /
    GMB_GEMINI_API_KEY / GMB_XAI_API_KEY — never reuse REVIEW_* names) and
    timeout/cap settings (document your chosen defaults and why, whether you
    reuse 45s/15s or justify different values for this use case).
 C. NEW gmb-service/app/services/ai/ package: port.py (GMBReviewReplyGenerator
    Protocol), input.py (GMBReplyGenerationInput/Result dataclasses per audit
    §13's field list), prompts.py, reply_validation.py (length/tone/
    no-invented-facts/no-unsupported-claims/no-inappropriate-content/
    no-keyword-stuffing), router_generators.py (RouterGMBReplyGenerator
    wrapping ai_lib.ProviderRouter), factory.py.
 D. NEW GMBReplyGenerationService (gmb-service/app/services/): Redis lock
    (new key prefix, does not collide with review-service's), rate limiting,
    server-side input construction from GmbReview + GmbBusinessContext,
    persistence, cap enforcement.
 E. NEW additive migration: a reply-generation-attempts table mirroring
    generated_reviews' append-only-attempt-with-is_current shape (attempt,
    status, error_kind, provider, model, tokens, input_hash, redacted
    input_snapshot, generated_text, edited_text, timestamps). Choose a table
    name consistent with gmb-service's existing gmb_* naming convention.
 F. NEW API endpoint(s) to trigger generation and read the current draft —
    gated by GMB's existing owner-JWT auth, no new auth mechanism.
 G. NEW tests: unit (fake adapters) + integration (real test DB), covering at
    minimum every row of the failure/fallback matrix in
    docs/AI_COMMON_ARCHITECTURE_AUDIT.md §24, plus the redaction/no-leak
    assertion pattern from review-service's smoke suite.

PROHIBITED:
 - Any Google Business Profile API call to publish a reply.
 - Any change to review-service or ai-lib.
 - Any cross-service call to review-service's provider-config table (that's
   AI-COMMON-5) — configure the provider chain locally (env vars / template
   mode) in this phase.
 - Any change to gmb-service's existing OAuth/discovery/review-sync code,
   models, or endpoints.

VERIFY:
 - New migration roundtrips cleanly (base→head→base→head), including a
   downgrade guard if attempt rows exist (mirror review-service's pattern).
 - Full existing gmb-service test suite (OAuth/locations/reviews/automation)
   still green, unmodified.
 - New test suite green.
 - Redaction proven: a test asserts no verbatim review text or business-
   context text appears in captured logs.
 - `docker compose config` valid; gmb-service image builds with the new
   dependency.
 - `.env.example` (gmb-service's own, NOT the root one) updated with the new
   vars; root .env.example untouched.

REPORT: new files, migration id, test results (new + existing suite counts),
redaction-test result, endpoints added (method/path/auth), git status,
explicit confirmation no Google publish call exists anywhere in the diff.

STOP after this phase. Do NOT begin AI-COMMON-4.
```

---

## AI-COMMON-4 — GMB post AI

```
ROLE: Senior backend engineer. Phase AI-COMMON-4 of the Sendlo Common AI
initiative. Do ONLY this phase. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1/2/3 merged.
Verify with `git log -1`. Full context: docs/AI_COMMON_ARCHITECTURE_AUDIT.md
§4(B), §14, docs/AI_COMMON_IMPLEMENTATION_PLAN.md (AI-COMMON-4 section).

INSPECT FIRST:
 - Re-read gmb-service/app/services/ai/ as it stands after AI-COMMON-3 — this
   phase EXTENDS that package, it does not create a parallel one.
 - Before writing any schema for post output fields, look up Google's CURRENT
   Business Profile posting API documentation (post types, CTA set, field
   constraints) — do NOT rely on the audit doc's placeholder field list, which
   was explicitly marked as needing verification at implementation time.
 - Confirm ai-lib's json_schema / structured-output path (used today by
   review-service's questionnaire generator) as the pattern to follow for
   structured post output.

OBJECTIVE: add Google Business Profile post DRAFT generation (generation +
persistence only, NO publishing to Google).

ALLOWED SCOPE (exactly):
 A. Extend gmb-service/app/services/ai/ with: GMBPostGenerator port/input/
    output dataclasses (structured: post text, CTA, optional title, post
    type/category, optional offer/event data — fields finalized against the
    real current Google API, not assumed), prompts.py addition,
    post_validation.py (policy/length/CTA-validity), RouterGMBPostGenerator.
 B. NEW GMBPostGenerationService, same pattern as AI-COMMON-3's
    GMBReplyGenerationService (lock, persistence, caps).
 C. NEW additive migration for a post-generation-attempts table.
 D. NEW API endpoints (generate/list/get a draft post) — no publishing.
 E. NEW tests, same layered shape as AI-COMMON-3.

PROHIBITED:
 - Any Google API call to publish a post.
 - Any change to AI-COMMON-3's reply-generation code, review-service, or
   ai-lib.
 - Any scheduling/calendar/approval-workflow feature — draft generation and
   persistence only.
 - Assuming output fields without checking Google's current API — if you
   cannot verify a field against real current documentation, omit it and note
   the gap in your report rather than guessing.

VERIFY: same checklist shape as AI-COMMON-3 (migration roundtrip, existing
suites green, new suite green, redaction proven, compose config valid, image
builds), PLUS explicit confirmation that the output schema was checked against
Google's real current posting API and a citation of what was verified.

REPORT: same shape as AI-COMMON-3's, plus the API-verification confirmation.

STOP after this phase. Do NOT begin AI-COMMON-5.
```

---

## AI-COMMON-5 — Provider configuration / admin integration

```
ROLE: Senior backend engineer. Phase AI-COMMON-5 of the Sendlo Common AI
initiative. Do ONLY this phase. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1..4 merged.
Verify with `git log -1`. Full context: docs/AI_COMMON_ARCHITECTURE_AUDIT.md
§9, §22, docs/AI_COMMON_IMPLEMENTATION_PLAN.md (AI-COMMON-5 section).

INSPECT FIRST:
 - Read review-service/app/api/v1/internal/ai_providers.py and
   app/api/deps.py's admin-service-caller dependency in full.
 - Read shared-lib/sendlo_shared/security/service_credential.py in full —
   confirm whether a non-admin peer-service-credential dependency already
   exists there (the audit's research found this pattern documented and used
   elsewhere, e.g. notification-service reading auth-service) and what its
   exact current shape/name is. Do not assume; read the code.
 - Read admin-service/app/clients/review_service_client.py's
   get_ai_providers/replace_ai_providers usage to confirm what must keep
   working unchanged.
 - Check gmb-service/.env.example for any already-declared but unused
   ADMIN_SERVICE_CREDENTIAL-style variable (the audit found one declared but
   unwired) that might already be the intended mechanism, or whether a new
   peer-credential variable is needed.

OBJECTIVE: let gmb-service (and future consumers) read review-service's
single-owned provider chain without duplicating the table and without making
GMB's generation hot path depend on review-service's uptime per-request.

ALLOWED SCOPE (exactly):
 A. review-service/app/api/v1/internal/ai_providers.py: add a second, neutral
    route alias (e.g. GET /api/v1/internal/ai/providers) served by the SAME
    handler/service/table as the existing
    GET /api/v1/internal/review/ai/providers — additive only, the original
    path and its behavior are unchanged.
 B. gmb-service/app/services/ai/: a small provider-config client + in-process
    cache (TTL: use shared-lib's existing peer-credential pattern for auth;
    choose a TTL — 60s is a reasonable default per the audit's Open Decision
    D2 — and document your choice) with a last-known-good fallback on fetch
    failure, wired into GMBReviewReplyGenerator's/GMBPostGenerator's factory
    functions.
 C. If a peer-service credential env var doesn't already exist for
    gmb-service→review-service calls, add it to both services' .env.example
    files (their own, not the root one) following the exact naming/shape
    convention shared-lib's service_credential module expects.

PROHIBITED:
 - Any new table or migration for provider config in gmb-service.
 - Any change to the provider-config data model (still
   provider/model/enabled/priority, no is_default).
 - Any per-business or per-service provider config — one global chain only.
 - Any change to AI-COMMON-1/2/3/4's already-shipped behavior.
 - Any change to admin-service's existing proxy behavior beyond what's
   necessary to keep it working unchanged (it must keep hitting the original
   path with identical results).

VERIFY:
 - A test that kills the peer connection mid-test and asserts gmb-service
   continues generating using its last cached chain (not a hard failure).
 - A test proving the new neutral route alias and the existing
   review-prefixed route return identical data for the same underlying table
   state.
 - admin-service's existing proxy tests (if any) still pass unmodified.
 - Security check: confirm the peer-service credential mechanism never
   returns an api_key field in the response (same guarantee the existing
   admin route already provides — verify it still holds through the alias).

REPORT: route added, cache/fallback test result, TTL chosen and why,
whether a new peer-credential var was needed or reused, git status.

STOP after this phase. Do NOT begin AI-COMMON-6.
```

---

## AI-COMMON-6 — Cross-service security/performance testing

```
ROLE: Senior backend engineer / QA. Phase AI-COMMON-6 of the Sendlo Common AI
initiative. Do ONLY this phase. This phase produces a VERIFICATION REPORT, not
new product code. STOP and report at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1..5 merged.
Verify with `git log -1`. Full context: docs/AI_COMMON_IMPLEMENTATION_PLAN.md
(AI-COMMON-6 section).

OBJECTIVE: verify, across both review-service and gmb-service, the privacy/
observability/timeout guarantees the architecture audit requires — end to
end, not just per-service unit assertions already in place.

ALLOWED SCOPE (exactly, all verification, no new feature code):
 A. Confirm no prompt/review-text/customer-text/API-key ever appears in logs
    across both services' AI paths (extend or run the existing smoke-suite-
    style log-scanning assertion against gmb-service's new paths too).
 B. Confirm the 45s/15s-shaped deadlines are enforced under actual latency
    injection (not just fake-adapter unit tests) for GMB's new paths.
 C. Confirm the redacted-snapshot discipline holds for GMB's persistence
    exactly as it does for review-service's (no verbatim third-party review
    text or business-context text in any persisted snapshot).
 D. Confirm review-service's Redis lock key prefix (review-gen:) and GMB's
    (from AI-COMMON-3) don't collide, and that concurrent review-generation +
    GMB-generation traffic shows no unexpected contention.
 E. Produce a written verification report with a pass/fail line per check.

PROHIBITED:
 - Implementing any fix for anything found broken — file it as a defect
   against the phase that introduced it and STOP; do not fix it inline.
 - Any new feature, schema change, or behavior change.

VERIFY: the report itself is the artifact — each of A-D must have an explicit
pass/fail with evidence (log excerpt references, timing measurements, etc.),
not a bare assertion.

REPORT: the verification report in full.

STOP after this phase. Do NOT begin AI-COMMON-7. If any check failed, do NOT
proceed to production verification until the relevant earlier phase is fixed
and re-verified.
```

---

## AI-COMMON-7 — Production verification

```
ROLE: Senior backend engineer / release manager. Phase AI-COMMON-7 of the
Sendlo Common AI initiative. Do ONLY this phase. This phase produces a GO/NO-GO
REPORT, not code. STOP at the end.

BASELINE: sendlo-backend main @ <CURRENT HEAD>, with AI-COMMON-1..6 complete
and AI-COMMON-6's verification report showing all checks passed.

OBJECTIVE: confirm the shipped state in a production-equivalent environment
before declaring the Common AI initiative complete.

ALLOWED SCOPE (exactly, verification only):
 A. Confirm ai-lib installs correctly through the actual deployment pipeline
    (not just local `pip install -e`).
 B. Confirm both services' /health endpoints report ai_generation correctly
    (config-presence only, zero real provider network call).
 C. Confirm the provider-config neutral route alias (AI-COMMON-5) is reachable
    from gmb-service's actual network position in the target environment.
 D. Confirm no secret appears logged or persisted anywhere across the full
    stack in this environment.
 E. Produce a written go/no-go report.

PROHIBITED: any code change of any kind.

REPORT: the go/no-go report, with evidence per check.

STOP. This is the final phase of the Common AI initiative as currently
planned — do not invent a next phase.
```
