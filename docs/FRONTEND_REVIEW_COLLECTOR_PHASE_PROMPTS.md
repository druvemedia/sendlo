# Frontend Review Collector — Phase Implementation Prompts

**Status:** DOCUMENTATION ONLY — these prompts are not to be executed as part of this audit phase.
**Baseline:** backend `main` @ `8af4a0a` (RC‑1…RC‑9, RC‑2‑AI, AI‑1, PH‑1, PH‑1‑FIX‑A).
**Read first:** `docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md` and `docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md`.

Each prompt below is **ready to paste** into a fresh Claude / Codex session to execute
**one** phase. They follow the established Sendlo workflow:
**inspect → audit → implement the approved phase only → verify → report → stop.**

Global rules baked into every prompt:
- Inspect the real repositories first; never trust a prior report or these docs blindly — re‑verify.
- Implement **only** the named phase's scope. Anything outside it is out of scope even if trivial.
- **No backend, schema, migration, API, or `shared-lib` changes.** If a phase needs a backend gap (GAP‑1…GAP‑8), stop and report — do not implement or fake it.
- Tests, accessibility checks, responsive checks, and API‑contract verification are part of "done".
- Keep git clean: one phase = one reviewable change set; no unrelated churn; do not touch lockfiles except for the dependencies the phase explicitly adds.
- End with an implementation report and **STOP** for review. Do not start the next phase.

---

## FRONTEND‑0 — Audit + architecture lock  *(this phase — already delivered by this doc set)*

```
ROLE: Frontend architect. Phase FRONTEND-0 of the Sendlo Review Collector frontend.

BASELINE: backend main @ 8af4a0a. Frontends: products/Sendlo (Next.js console),
products/sendlo-admin (Vite Super Admin). No customer collector app exists.

OBJECTIVE: Produce (do NOT implement anything) three documents:
  docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md
  docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md
  docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md

ALLOWED: reading any repo; creating ONLY those three docs.
PROHIBITED: any frontend/backend source, schema, API, dependency, package.json,
lockfile, or config change. No mock servers, no fake data.

REQUIRED WORK:
 1. Inspect products/Sendlo, products/sendlo-admin, products/Sendlo-App,
    products/sendlo-website, and sendlo-backend/review-service +
    /admin-service + /shared-lib + /infra/nginx.
 2. Verify every review-service endpoint (method, path, auth, request, response,
    status codes, error codes, rate-limit scope, emitted events) against
    review-service/app/api/v1/** and app/schemas/** — quote code, invent nothing.
 3. Determine the exact frontend architecture for customer / owner / super-admin.
 4. Design all screens, states, routes, error handling, a11y, security, analytics,
    deployment, and a phased plan with per-phase implementation prompts.
 5. List every BACKEND API GAP the desired UI needs; do NOT implement them.

VERIFY: docs internally consistent; IDs cross-referenced; no invented endpoints;
git shows only the three new docs.

REPORT: the "FINAL AUDIT REPORT" structure (repository / existing frontend /
customer / business owner / super admin / backend gaps / proposed phases /
documentation created / validation / git).

STOP after the documents. Do NOT begin FRONTEND-1.
```

---

## FRONTEND‑1 — Foundations

```
ROLE: Senior frontend engineer. Phase FRONTEND-1 of the Sendlo Review Collector frontend.
Do ONLY this phase. STOP and report at the end.

BASELINE:
 - backend main @ <CURRENT HEAD> — verify with `git -C sendlo-backend/sendlo log -1`.
 - products/Sendlo: Next.js 15.5.20 App Router, React 19, npm, custom fetch client
   (src/services/interceptor.ts), TanStack Query, zustand auth, shadcn/ui "base-nova",
   Tailwind v4 tokens in src/app/globals.css. Read products/Sendlo/AGENTS.md and
   node_modules/next/dist/docs/ BEFORE writing any Next code.
 - products/sendlo-admin: Vite 8 + React 19 + react-router-dom 7, axios apiClient
   (src/api/client.ts, base /api/v1/admin), PermissionRoute RBAC, shadcn/ui.
 - No customer collector app exists.
 - Full contracts + rationale: docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md
   (§2, §10, §12, §21, §22) and docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md (§3).

INSPECT FIRST (and write findings into the report):
 - Confirm the review-service contracts in AUDIT §3 still match the code.
 - Confirm products/Sendlo has no /reviews routes and that nav-items.ts still has
   the commented "Reviews" entry and WORKSPACE_ROUTE_PREFIXES includes "/reviews".
 - Confirm sendlo-admin has no review pages/permissions.
 - Confirm neither repo has a test runner.

OBJECTIVE: stand up skeletons + shared layers + tooling. NO user-facing feature screens.

ALLOWED SCOPE (exactly):
 A. NEW app products/sendlo-collector:
    - Next.js 15 App Router + React 19 + TS scaffold (npm).
    - Copy the :root/.dark Tailwind token block from Sendlo/src/app/globals.css.
    - lib/collectorClient.ts (fetch wrapper, envelope unwrap, CollectorApiError; NO auth branch).
    - lib/session.ts (sessionStorage keyed by "review:{token}").
    - lib/stateMachine.ts (SessionState -> canonical step; guard/redirect; branch inference) + unit tests.
    - app/r/[token]/layout.tsx (CollectorLayout shell + StepProgress placeholder + ErrorBoundary),
      app/r/[token]/error.tsx (maps CollectorApiError -> full-screen inactive/expired/not-found/rate-limited),
      app/not-found.tsx.
    - Response headers: Referrer-Policy + a strict CSP (see PLAN §16).
    - env: NEXT_PUBLIC_REVIEW_PUBLIC_BASE_URL (default "" in prod).
    - Toolchain: Vitest + @testing-library/react + jsdom + MSW + Playwright + @axe-core/playwright;
      a CI workflow (typecheck, lint, unit, build, Playwright, axe).
 B. products/Sendlo:
    - config/env.ts: add reviewApiUrl = required("NEXT_PUBLIC_REVIEW_API_URL", ...).
    - src/api/review.ts: endpoint functions for ALL console /review/* routes (thin, mirror src/api/analytics.ts).
    - src/types/review.ts: every request/response type from AUDIT §3.2 (+ analytics shapes).
    - src/lib/queryKeys.ts: extend `qk` with review* keys per PLAN §12.2.
    - src/services/interceptor.ts: add a `responseType: "blob"` branch (for QR).
    - Add missing primitives via the project's shadcn flow: dialog, alert-dialog, tabs,
      select, textarea, radio-group, progress, skeleton, table. Keep in src/components/ui/.
    - src/app/(protected)/reviews/layout.tsx (ChannelWorkspaceLayout + ErrorBoundary + Suspense skeleton)
      and a placeholder src/app/(protected)/reviews/page.tsx.
    - Un-comment the "Reviews" nav item in src/components/layout/nav-items.ts.
    - Toolchain: Vitest + RTL + MSW + Playwright + axe + CI workflow.
 C. products/sendlo-admin:
    - src/api/review.ts + src/types/review.ts: the GAP-1 proxy contract as TYPES ONLY (no live calls).
    - VITE_FEATURE_REVIEW_ADMIN flag (default false) in .env.example + a typed accessor.
    - src/lib/nav.ts + src/router.tsx: review nav/route entries behind the flag, rendering PlaceholderPage.
    - Toolchain: Vitest + RTL + MSW + Playwright + axe + CI workflow.

PROHIBITED:
 - Any real review feature screen or real API call from a screen (types/among skeletons only).
 - Any Super Admin live integration (GAP-1 not done).
 - Backend/schema/API/shared-lib changes.
 - New runtime dependencies in Sendlo/sendlo-admin beyond the shadcn primitives listed
   (dev/test tooling is allowed). No new state-management library.
 - Touching lockfiles except for the additions above.

VERIFY:
 - All three apps: typecheck + lint + build + unit + Playwright + axe run green in CI.
 - stateMachine.ts unit tests cover every SessionState and both branches.
 - collectorClient envelope/error tests pass (success -> data; failure -> CollectorApiError with status+code+requestId).
 - /reviews renders the placeholder inside the workspace; app sidebar collapses to a rail on /reviews.
 - collector /r/anything renders "not found" without a crash.
 - `git status` shows only the files in ALLOWED SCOPE.

REPORT: repo HEADs; exact files created/changed; dependencies added (with why);
CI status per repo; any AUDIT §3 contract drift found; screenshots of the three
skeletons (light+dark); confirmation nothing outside scope changed.

STOP. Do NOT begin FRONTEND-2.
```

---

## FRONTEND‑2 — Customer Review Collector

```
ROLE: Senior frontend engineer. Phase FRONTEND-2. Do ONLY this phase. STOP and report at the end.

BASELINE:
 - products/sendlo-collector exists from FRONTEND-1 (Next.js 15 App Router, collectorClient,
   session.ts, stateMachine.ts, CollectorLayout, error.tsx, test+a11y+CI toolchain).
 - Public API contract: docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md §3.1 (P1–P17), §3.1.4 state machine.
 - UX spec: docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md §7 (flow + per-step),
   §14 (state), §15 (errors), §16 (security), §17.3 (analytics), §18 (a11y), §19.1 (mobile), §20 (perf).
 - Screens C-01..C-13, routes in PLAN §6.1.

INSPECT FIRST:
 - Re-verify every P1–P17 request/response field and status code against
   review-service/app/api/v1/public/** and app/schemas/*public*.py. Note any drift.
 - Stand up review-service + Redis + Postgres locally; seed a niche + services + an
   ACTIVE campaign; capture a real public_token. Document the seed steps in the report.
 - Confirm rate-limit scopes and the per-session generation caps (config.py:
   review_ai_max_generations_per_session=3, review_ai_max_attempts_per_session=10).

OBJECTIVE: the complete anonymous customer flow, both branches, resilient to
refresh / expiry / rate-limit / offline / generation failure. Server-authoritative state.

ALLOWED SCOPE:
 - Routes: /r/[token], /services, /questions, /your-words, /review, /feedback, /done
   (+ 404/410/429/offline renders) per PLAN §6.1.
 - Components: StarRating, StepProgress, QuestionField (Single/Multi/Text), CharCounter,
   ReviewEditor, CopyButton, GoogleHandoffButton, StickyActionBar, FullScreenMessage, OfflineBanner.
 - Session restore per PLAN §7.4 (branch probing — GAP-6 is NOT available; do not add a
   /r/{token}/session call).
 - Generation UX: working (role="status", no fake progress) / ready / failed(502) /
   lock-busy(409 -> poll GET /r/{token}/review ~3s up to ~90s) / cap(429).
 - Error taxonomy: every PLAN §15 row that can occur in the collector.
 - FE-safe analytics only (PLAN §17.3) — PII-free, optional; NO new review-service events;
   never send session_token/public_token/any text.
 - Security: session_token in sessionStorage only; Referrer-Policy + rel="noopener noreferrer"
   on the Google link; no dangerouslySetInnerHTML; plain-text rendering of review/feedback.

PROHIBITED:
 - Any Google auto-submit / Google API call. The client only navigates to the URL the
   redirect endpoint returns as JSON.
 - Owner or admin screens.
 - Wording implying the review was posted/submitted/published to Google. Allowed:
   "Copied", "Continue to Google", "Open Google Reviews".
 - Weakening any backend state-machine rule (no client-side state guessing; render from `state`).
 - Backend/schema/API changes. New runtime deps beyond what FRONTEND-1 established
   (TanStack Query optional; no chart/date/analytics SDK).

VERIFY (all must pass):
 - E2E (Playwright): GOOGLE branch end-to-end (rating -> services -> questionnaire ->
   words -> generate -> edit -> regenerate within cap -> copy -> redirect -> done);
   PRIVATE branch (rating 1-3 -> feedback -> done).
 - Refresh at EVERY step resumes at the correct step; browser back/forward safe.
 - Error E2E: 404->C-11, 410 inactive->C-09, 410 expired->C-10 + "start over",
   409 duplicate rating -> resume, idempotent words/feedback replay, 429->C-12 + disabled
   action, 502->C-05 retry + "write it myself", 409 gen lock -> poll -> ready, offline
   -> banner + auto-retry, generation timeout -> treated as ai_unavailable.
 - a11y: axe on every screen in light+dark; full flow completable keyboard-only; focus
   moves to heading on step change and announced; counters throttled; reduced-motion path.
 - Responsive: 360 / 414 / 768 / 1280; sticky action bar never covers a focused input with
   the on-screen keyboard open.
 - Perf: Lighthouse mobile on C-01 — Perf >= 90, A11y = 100.
 - Privacy: grep the network + logs — no session_token, public_token, or customer text
   leaves the app except to the review API.
 - Copy audit: no "posted/submitted/published to Google" anywhere.

REPORT: contract drift found; local seed steps; files added; every E2E + a11y +
responsive result with screenshots (each screen, both themes, plus each error screen);
Lighthouse numbers; confirmation of the privacy + copy audits; `git status` scoped.

STOP. Do NOT begin FRONTEND-3.
```

---

## FRONTEND‑3 — Business Owner panel (core)

```
ROLE: Senior frontend engineer. Phase FRONTEND-3. Do ONLY this phase. STOP and report at the end.

BASELINE:
 - products/Sendlo with FRONTEND-1 foundations (src/api/review.ts, src/types/review.ts,
   qk review* keys, ui primitives added, (protected)/reviews/layout.tsx workspace + placeholder).
 - Console contract: docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md §3.2. Screens/spec:
   docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md §6.2, §8, §10.2, §12.2, §13.2, §14.2.
 - Reuse the existing pattern: src/api/review.ts (thin) -> src/hooks/review/useXxx.ts
   (TanStack Query) -> components. Reuse ApiError, envelope, form-field, submit-button,
   empty-panel, error-banner, status-pill, ChannelWorkspaceLayout. NO new state library.
 - Read products/Sendlo/AGENTS.md + node_modules/next/dist/docs/ before Next code.

INSPECT FIRST:
 - Re-verify §3.2 request/response fields + status codes against
   review-service/app/api/v1/console/{businesses,locations,campaigns,business_context,business_services}.py
   and app/schemas/**. Note drift.
 - Confirm GAP-5 (no niche catalog list endpoint) is still true. Do NOT fake a niche list.
 - Log in as a real creator against a running stack.

OBJECTIVE: businesses, locations, campaigns + QR, service adopt-list, business context.

ALLOWED SCOPE:
 - Screens O-01..O-06, O-09, O-12 (PLAN §5.2). Routes per PLAN §6.2 down to
   /reviews/businesses/[businessId]/context and .../services.
 - Endpoints: /review/businesses/* ; /review/businesses/{id}/locations + /review/locations/{lid} ;
   /review/locations/{lid}/campaigns + /review/campaigns/{cid} (+ /activate, /deactivate, /qr) ;
   /review/businesses/{id}/services (GET/PUT) ;
   /review/businesses/{id}/context (GET/POST) + /context/{v}/activate.
 - QR: fetch via apiRequest blob branch -> URL.createObjectURL; offer PNG + SVG download +
   "Copy public link" (public_review_url) + a print stylesheet.
 - Niche: render the free-text `niche` field + an "advanced: niche id (UUID)" input with a
   visible "a niche picker is coming" note (GAP-5). Do NOT stub a list.
 - Components: BusinessForm, LocationForm, CampaignForm, QrPanel, ServiceToggleList,
   ContextForm, the workspace nav. react-hook-form + zod for all forms.
 - States: list/empty/loading(skeleton)/form/validation(422 -> map errors[].field)/
   404-not-in-your-account/delete-confirm(typed name for business)/deactivate-warning/
   unsaved-changes guard. Optimistic + rollback ONLY for campaign activate/deactivate and
   service toggle.
 - Analytics: emit FE-safe trackEvent() for created/downloaded/saved (PLAN §17.2); add
   names to src/types/analytics.ts.

PROHIBITED:
 - Questionnaire drafts, RC-6 analytics screens, owner inbox (that's FRONTEND-4 / GAP-3).
 - Any Super Admin work.
 - Backend/schema/API changes; faking GAP-5.
 - New runtime deps (recharts already present but not used here).

VERIFY:
 - E2E: login -> create business -> location -> campaign -> download QR (PNG + SVG) ->
   copy public link -> scan/deep-link it into the FRONTEND-2 collector and complete a flow.
 - E2E: toggle a service -> confirm it appears/disappears in the collector questionnaire.
 - E2E: business context save -> new active version; re-activate a prior version.
 - Ownership: a second account's business/location/campaign id -> "not found in your
   account" (no data leak, no 403 detail leak).
 - Unit: zod schemas; QR blob fetch; optimistic toggle rollback on injected error; 422
   field mapping.
 - a11y: axe on every screen (light+dark); forms keyboard-operable; dialogs trap focus,
   Esc closes, focus returns.
 - Responsive: 375 / 1024 / 1440; tables -> card list under md.

REPORT: contract drift; files added/changed; every E2E + unit + a11y + responsive
result with screenshots; confirmation no new state lib and no faked niche list; `git status` scoped.

STOP. Do NOT begin FRONTEND-4.
```

---

## FRONTEND‑4 — Business Owner panel (questionnaires + analytics)

```
ROLE: Senior frontend engineer. Phase FRONTEND-4. Do ONLY this phase. STOP and report at the end.

BASELINE:
 - products/Sendlo with FRONTEND-1 + FRONTEND-3.
 - Contracts: AUDIT §3.2 (questionnaire-drafts, analytics). Spec: PLAN §6.2, §8.2 (O-07/O-08/O-10),
   §10.2, §12.2, §18.5 (chart a11y), §20.
 - recharts is already a Sendlo dependency; load it lazily on the analytics route only.

INSPECT FIRST:
 - Re-verify questionnaire-drafts + analytics request/response/status against
   review-service/app/api/v1/console/{questionnaire_drafts,analytics}.py and app/schemas/**.
 - Confirm TIMESERIES_METRICS membership handling: a bad `metric` returns 422 whose message
   lists the valid metrics. Decide: fetch-once-and-parse, or a doc-synced constant + a test
   that asserts the message. Document the choice.
 - Confirm GAP-4 (no non-draft published-questionnaire read) still true.
 - Confirm the analytics max range is 366 days (config: review_analytics_max_range_days).

OBJECTIVE: per-business AI questionnaire drafts (generate / preview / publish / discard /
history) and RC-6 analytics (overview / funnel / campaigns / timeseries / ratings / services).

ALLOWED SCOPE:
 - Screens O-07, O-08, O-10. Routes:
   /reviews/businesses/[businessId]/services/[serviceId]/questionnaire (+ /[versionId]),
   /reviews/analytics.
 - Endpoints: POST/GET .../questionnaire-drafts, GET .../questionnaire-drafts/{v},
   POST .../{v}/publish, POST .../{v}/discard ; GET /review/analytics/{overview,funnel,
   campaigns,timeseries,ratings,services}.
 - Questionnaire UI: draft list (version/status/generated_by/model/generated_at) + read-only
   question preview from DraftVersionResponse.questions. Actions: Generate (optional objective
   textarea) with a seconds-long progress state; Publish (confirm dialog: "replaces the live
   questionnaire; in-progress sessions keep the previous version"); Discard (confirm).
   A disabled "Live version" tab with a "preview coming soon" note (GAP-4). NO manual question editor.
 - Analytics UI: filter bar (business required; scope All/by campaign/by location; period
   presets + custom range, block > 366 days client-side with the API's message). Tabs:
   Overview (KPI tiles + deltas), Funnel (stage bars + step %), Campaigns (sortable table),
   Trends (single-metric timeseries line, lazy recharts), Ratings (distribution + average +
   positive %), Services (table). Every chart has a text alternative (data-table toggle or
   aria-label summary). Filters live in URL search params.
 - trackEvent("review_questionnaire_generated" | "review_questionnaire_published" |
   "review_analytics_viewed" {tab}).

PROHIBITED:
 - Manual question/option editing (backend unsupported).
 - Owner inbox / reading review or feedback text (GAP-3).
 - Super Admin work. Backend/schema/API changes. Faking GAP-4.

VERIFY:
 - E2E: generate a draft -> preview -> publish -> start a NEW collector session and confirm
   the served questionnaire changed; an already-in-progress session keeps the old version
   (demonstrate or assert via a pinned-version check). Discard works.
 - E2E: analytics renders all six views with business + scope + period; switching scope/period
   refetches; a > 366-day custom range is blocked with the exact API message.
 - Unit: range-cap guard; metric allow-list handling; chart data transforms; publish confirm gating.
 - a11y: axe on O-07/O-08/O-10 (light+dark); each chart has a working text alternative;
   keyboard operable.
 - Responsive: 375 / 1024 / 1440; one metric/chart at a time on mobile.
 - Perf: recharts not in the main bundle; only loaded on /reviews/analytics (verify with a
   bundle report).

REPORT: contract drift; TIMESERIES_METRICS handling choice; files; E2E + unit + a11y +
responsive + bundle results with screenshots; `git status` scoped.

STOP. Do NOT begin FRONTEND-5.
```

---

## FRONTEND‑5 — Super Admin panel  *(gated on GAP‑1 + GAP‑2)*

```
ROLE: Senior frontend engineer. Phase FRONTEND-5. Do ONLY this phase. STOP and report at the end.

BASELINE:
 - products/sendlo-admin with FRONTEND-1 placeholders (src/api/review.ts types, VITE_FEATURE_REVIEW_ADMIN,
   nav/route entries -> PlaceholderPage).
 - Spec: docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md §9, §6.3, §12.3, §13.3.
   Internal contract being proxied: docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md §3.3.
 - Screens A-01..A-05.

GATING CHECK (do this FIRST and STOP if it fails):
 - Verify admin-service exposes /api/v1/admin/review/* proxy routes (GAP-1) AND the
   permission codes review_ai.read/manage, review_catalog.read/manage, review_context.manage
   exist in the admin RBAC catalog + a super-admin role (GAP-2).
   Check: admin-service/app/api/v1/** for a review router; admin-service clients for a
   review_service_client; the permission/role seed for the codes.
 - IF EITHER IS MISSING: do NOT implement live screens. Confirm the FRONTEND-1 placeholders
   still render behind VITE_FEATURE_REVIEW_ADMIN=false, write a short report saying
   "FRONTEND-5 blocked on GAP-1/GAP-2: <exactly what is missing>", and STOP.

INSPECT FIRST (only if the gate passes):
 - Verify the exact proxied request/response shapes admin-service returns (they should mirror
   review-service /internal/review/*, but confirm — envelope, field names, status codes).
 - Confirm the api_key field is rejected (422) end-to-end through the proxy.
 - Log in as an admin WITH and WITHOUT the review_* permissions.

OBJECTIVE: AI provider chain editor, global catalog + questionnaires, super-admin business
context override.

ALLOWED SCOPE (gate passed):
 - Screens A-01 (/review/ai-providers), A-02 (/review/catalog),
   A-03 (/review/catalog/services/[serviceId]/questionnaire),
   A-04 (/review/businesses/[businessId]/context), optional A-05 health badge.
 - AI provider editor: an ordered list (up/down buttons, keyboard-operable — NOT drag-only) of
   {provider, model, enabled(switch)}; priority is DERIVED from list order (index) on save;
   max 16 rows; Save disabled until dirty; confirm dialog ("replaces the whole chain;
   priority 0 = default"); PUT the entire array; 422 -> map errors[].field to the row.
   NO api_key field anywhere; show the static "keys are backend env secrets" note.
 - Catalog editor + global questionnaire drafts: mirror the owner questionnaire UX (generate
   with objective + AI context form / preview / publish confirm / discard). NO manual editing.
 - Super-admin context: BusinessContextContent form + a business lookup
   (GET /api/v1/admin/review/businesses); warn "super-admin context takes precedence".
 - RBAC: nav entries hidden (not disabled) without the code; PermissionRoute renders a 403
   view; assume admin-service ALSO enforces + audits (do not rely on the UI).
 - Reuse GenericResourceTable, Pagination, ui/dialog, ui/switch, ui/tabs, ErrorState.
 - Flip VITE_FEATURE_REVIEW_ADMIN default to true only if the gate passed AND staging works.

PROHIBITED:
 - Model discovery, a provider "test connection" button, cost/billing dashboards,
   per-business AI provider settings, manual question editing (all unsupported — PLAN §9.5).
 - Calling review-service /internal/* or /api/v1/r/* directly.
 - Any backend/schema/API/shared-lib change (including in admin-service — if the proxy is
   wrong, report it as a GAP, do not fix it here).

VERIFY:
 - E2E (gate passed): permitted admin views -> reorders -> toggles -> saves the provider
   chain -> reload persists; priority reflects order; api_key field absent (assert in DOM);
   inject a 422 -> row-level error shown.
 - E2E: unpermitted admin -> nav hidden AND a direct route visit -> 403 view AND (independently)
   the API call returns 403.
 - E2E: global questionnaire generate -> publish (confirm) -> discard.
 - E2E: super-admin context save -> active SUPER_ADMIN version.
 - Unit: priority-from-order transform; the "no api_key field" guarantee; dirty-state gating.
 - a11y: axe on all screens; the reorder list fully keyboard-operable.
 - Responsive: usable >= 768px; editor rows stack below that.

REPORT: gate result (pass/fail + exactly what was checked); if failed -> "blocked" report and
stop; if passed -> proxied contract confirmation, files, all E2E/unit/a11y/responsive results
with screenshots, audit-log verification note, flag state, `git status` scoped.

STOP. Do NOT begin FRONTEND-6.
```

---

## FRONTEND‑6 — Polish / a11y / responsive / performance / QA / release audit

```
ROLE: Senior frontend engineer + QA. Phase FRONTEND-6. Do ONLY this phase. STOP and report at the end.

BASELINE:
 - FRONTEND-2 (collector), FRONTEND-3 + FRONTEND-4 (owner) delivered; FRONTEND-5 delivered
   OR shipped as flagged placeholders (record which).
 - Targets: docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md §18 (a11y), §19 (responsive),
   §20 (perf), §21.4 (full E2E matrix), §25 (acceptance criteria), §15 (error taxonomy).

INSPECT FIRST:
 - Re-run all existing suites; list current failures/flakes.
 - Re-verify the review-service contracts one more time against the code; note any drift
   introduced by backend changes since FRONTEND-2.
 - Inventory every screen's empty / loading / error state.

OBJECTIVE: harden all three surfaces to the §25 acceptance bar and produce a release audit.

ALLOWED SCOPE:
 - Cross-browser E2E: Chromium + WebKit + Firefox for the collector flow; Chromium for owner/admin.
 - Real-device or device-emulation pass for the collector (iOS Safari + Android Chrome):
   sticky action bar vs on-screen keyboard, safe-area insets, 16px inputs, one-handed reach.
 - a11y: axe on 100% of screens in BOTH themes; a keyboard-only run of the full customer
   flow AND the owner create-campaign flow; focus-management assertions on every route/step/
   tab change; reduced-motion path; contrast audit of the token set in both themes; chart
   text-alternatives verified.
 - Error taxonomy: an E2E per PLAN §15 row that can occur on each surface (customer/owner/
   admin), asserting the mapped message + retry + navigation.
 - Performance: Lighthouse budgets — collector C-01 mobile Perf >= 90, A11y = 100,
   Best Practices >= 95; enforce bundle-size budgets in CI (collector shared JS < 90KB gz;
   /reviews route chunk lazy; recharts only on analytics); no CLS from skeletons.
 - Privacy audit: assert (network capture + log scan) that no session_token, public_token,
   or customer free-text leaves the collector except to the review API; product-analytics
   payloads carry only enums/numbers/buckets.
 - Copy audit: automated check that "posted to Google" / "submitted to Google" /
   "published your review" appear NOWHERE; only "Copied" / "Continue to Google" /
   "Open Google Reviews".
 - Print stylesheet for the campaign QR (owner).
 - A staging smoke run of all three apps end-to-end.
 - Produce docs/FRONTEND_REVIEW_COLLECTOR_RELEASE_AUDIT.md (results, screenshots index,
   Lighthouse numbers, open risks, sign-off checklist).

PROHIBITED:
 - New features or new screens.
 - Backend/schema/API changes.
 - Silencing a failing test instead of fixing it (a genuinely out-of-scope failure must be
   reported, not skipped without a note).

VERIFY: every checkbox in PLAN §25 (customer, business owner, super admin OR "flagged
placeholder", cross-cutting) is checked with evidence. CI green on all three repos with the
new budgets/gates.

REPORT: the release audit doc path; per-repo CI status; the full §25 checklist with
pass/fail + evidence links/screenshots; Lighthouse + bundle numbers; the privacy + copy
audit results; remaining risks and any newly discovered BACKEND GAP; `git status` scoped.

STOP. Hand off for release sign-off.
```

---

## Appendix — cross‑phase guardrails to paste if scope creep appears

```
If, mid-phase, you find work that is clearly needed but outside this phase's ALLOWED SCOPE:
 - Do NOT do it.
 - Add it to the report under "Discovered, deferred to a later phase / a backend gap".
 - Continue only the named phase.

If a phase depends on a BACKEND API GAP (GAP-1..GAP-8 in the AUDIT):
 - Do NOT implement the backend.
 - Do NOT build a fake server / mock endpoint that the shipped app talks to.
 - Ship the dependent screen as a flagged placeholder and report the block.

Every phase ends with:
 - `git status` / `git diff --stat` in the report, proving scope.
 - review-service contract re-verification notes (drift or "no drift").
 - test + a11y + responsive evidence.
 - an explicit "STOP — awaiting review of FRONTEND-<n>" line.
```

---

**FRONTEND AUDIT + IMPLEMENTATION SPECIFICATION COMPLETE — IMPLEMENTATION NOT STARTED.**
