# Frontend Review Collector — Implementation Plan & Specification

**Status:** SPECIFICATION — DOCUMENTATION ONLY. IMPLEMENTATION NOT STARTED.
**Baseline backend:** `main` @ `8af4a0a` (RC‑1…RC‑9, RC‑2‑AI, AI‑1, PH‑1, PH‑1‑FIX‑A). **Re-baselined 2026-10-03 @ `9ce9b53` — see the Re-baseline box below.**
**Read first:** `docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md` (repo + contract audit, screen inventory, gaps, traceability).
**Phase prompts:** `docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md`.

> ## Re-baseline — 2026-10-03 (backend `main` @ `9ce9b53`)
>
> This document was written against `8af4a0a`. Eight later commits changed review-service's API/schemas
> (`e429003`, `5993b72`, `86c6622`, `41fa626`, `a81fb62`, `748364e`, `cda5d96`, `18046b7`). The current
> **client contract** is [`docs/frontend-integration/13-review-collector.md`](frontend-integration/13-review-collector.md),
> verified against the generated OpenAPI route list. Where the text below disagrees with this box or with
> chapter 13, **this box and chapter 13 win**. The body below is kept for its UX/screen/traceability
> detail.
>
> **Backend gap status (as implemented — note the paths that differ from what was proposed below):**
>
> | Gap | Status at `9ce9b53` | What actually shipped |
> |---|---|---|
> | GAP-1 admin proxy | **Implemented**, one item missing | `GET/PUT /api/v1/admin/review/ai/providers`, `GET/PUT …/ai/image-providers`, `PUT …/catalog`, `GET …/catalog/niches`, `GET …/catalog/niches/{niche_id}`, service- **and** niche-level `…/questionnaire-drafts` (+`/{v}`, `/publish`, `/discard`), `PUT …/businesses/{business_id}/context`. **Not shipped:** the proposed `GET /api/v1/admin/review/businesses` lookup, and `GET …/catalog` is `GET …/catalog/niches` instead |
> | GAP-2 RBAC codes | **Implemented** | `review_ai.read`, `review_ai.manage`, `review_catalog.read`, `review_catalog.manage`, `review_context.manage` |
> | GAP-3 owner content | **Implemented at different paths** | `GET /api/v1/review/reviews?business_id=…` (GOOGLE branch, 4–5★) and `GET /api/v1/review/feedback?business_id=…` (PRIVATE branch, 1–3★); filters `campaign_id`, `location_id`, `rating`, `date_from`, `date_to`; `page`/`page_size` (25 / max 100); `metadata.total`. Read-only; no "mark handled" action exists. The proposed `/businesses/{id}/generated-reviews`, `/private-feedback`, `/review-collections` paths do **not** exist |
> | GAP-4 published preview | **Implemented** | `GET /api/v1/review/businesses/{id}/services/{sid}/questionnaire` → `{ id, version, status, is_business_override, published_at, question_count, questions[] }` (not the proposed `source: "BUSINESS"\|"CATALOG"`); `404` if nothing is published |
> | GAP-5 niche list | **Implemented at a different path** | `GET /api/v1/review/catalog?include_inactive=false` → `{ niches: [{ id, slug, name, is_active, services: [...] }] }`. There is **no** `GET /review/niches` |
> | GAP-6 session restore | **Implemented** | `GET /api/v1/r/{token}/session?session_token=…` → `{ state, rating, route, google_review_url }` (no `expires_at`); `404` unknown token/session, `410` inactive/expired |
> | GAP-7 campaign kit | **Deferred** | `settings` is documented as an opaque object, capped at 8000 serialized bytes; QR stays `GET …/qr?format=png\|svg` |
> | GAP-8 CORS | Deployment item, **not re-verified** | Production routes `/api/v1/r/*` for `sendlo.one` through `api.sendlo.app` (see the comment above the `/api/v1/r` location in `infra/nginx/conf.d/sendlo.conf`) |
>
> **Other contract changes since `8af4a0a`:**
> - **Business images:** `POST/DELETE /api/v1/review/businesses/{id}/logo` and `…/welcome-image`
>   (`multipart/form-data`, field `file`; JPEG/PNG/WEBP; 8 MB; resized to ≤1024 px / ≤1920 px; stored as
>   WEBP; 20 uploads/hour). `BusinessResponse` gains `logo_url` and `welcome_image_url`.
> - **Collector landing payload** (`GET /r/{token}`) `business` gains `logo_url` and `welcome_image_url`,
>   so the collector **does** have business images now.
> - **`POST /r/{token}/words`: `text` is now optional** (defaults to `""`; ≤5000), so a customer can finish
>   the GOOGLE route with no free text. **`POST /r/{token}/feedback` is unchanged: `text` is still required.**
> - The production API host is `https://api.sendlo.app` (verified live 2026-10-03).
> - **Mobile scope:** the creator mobile app has no Review Collector surface planned (audit §1.1). If that
>   changes, every owner route works from mobile; the customer `/r/*` flow stays web-only.

This document is the single reference a developer needs to implement the Review
Collector frontend without re‑deriving the architecture. All API contracts are
quoted from the audit, which quotes the code.

> **Non‑negotiable product rule:** Sendlo **does not submit reviews to Google**.
> The customer copies text and is handed a link. UI copy must never say
> "posted", "submitted to Google", or "published your review". Allowed:
> "Copied", "Continue to Google", "Open Google Reviews".

---

## Table of contents
1. Executive summary
2. Current frontend architecture
3. Current Review Service architecture
4. Integration architecture
5. Persona definitions
6. Route architecture
7. Customer experience
8. Business owner experience
9. Super Admin experience
10. UI component architecture
11. Design system reuse
12. API contract mapping
13. Authentication / authorization
14. State management
15. Error handling
16. Security
17. Analytics
18. Accessibility
19. Responsive / mobile strategy
20. Performance
21. Testing
22. Deployment / domain architecture
23. Backend API gaps
24. Phase plan
25. Acceptance criteria
26. Risks
27. Deferred items
28. Traceability matrix

---

## 1. Executive summary

The Review Collector backend (`review-service`) is production‑grade and feature‑complete
for RC‑1…RC‑9 + AI‑1 + PH‑1. **No frontend for it exists.** Three surfaces must be built:

| Surface | Where it lives | Persona | State |
|---|---|---|---|
| Customer collector (`/r/{token}`) | **new app** on `sendlo.one` | anonymous Reviewer | greenfield |
| Business Owner console | **`Sendlo`** Next.js app, new `/reviews` workspace | Creator (JWT) | greenfield inside a mature app |
| Super Admin panel | **`sendlo-admin`** Vite app, new `/review/*` pages | Super Admin (JWT + RBAC) | greenfield; **blocked by backend gaps GAP‑1/GAP‑2** |

**Recommended approach:** reuse each host app's existing patterns verbatim
(`apiRequest`/`ApiError`/`qk` in the console; `apiClient`/`unwrap*`/`PermissionRoute`
in admin); build the collector as a small dedicated Next.js app that reuses only the
Tailwind design tokens. Introduce a test + accessibility toolchain (neither repo has one).
Ship in six phases behind an approval gate.

**What blocks a full delivery today:**
- Super Admin panel needs admin-service proxy routes + RBAC codes (**GAP‑1**, **GAP‑2**).
- Owner "read the actual reviews / private feedback" screen needs a content endpoint (**GAP‑3**).
- Owner niche picker needs a niche catalog list (**GAP‑5**).
- A customer frontend must be **deployed on `sendlo.one`** — Nginx currently serves no `location /` there (**deployment**, §22).

---

## 2. Current frontend architecture

### 2.1 `Sendlo` (business console) — adopt as‑is
- **Next.js 15.5.20 App Router**, React 19, TS 5, **npm**. `AGENTS.md`: read `node_modules/next/dist/docs/` before writing Next code.
- Route groups: `src/app/(auth)/`, `src/app/(protected)/`. No `middleware.ts`.
- **HTTP:** custom `fetch` wrapper `apiRequest<T>(baseUrl, path, { method, body, auth=true, headers })` in `src/services/interceptor.ts`. Returns `envelope.data`; throws `ApiError` on `!ok || !success`. One reactive 401 retry via `ensureFreshAccessToken(0)`. **Do not add axios** (present but unused).
- **Auth:** access token in memory (`src/store/authStore.ts` zustand); refresh token in `localStorage`/`sessionStorage` (`src/lib/tokenStorage.ts`); single‑flight silent refresh (`src/services/refresh.ts`). `(protected)/layout.tsx` redirects to `/login` when `status==="unauthenticated"`.
- **Server state:** TanStack Query v5. Keys: `src/lib/queryKeys.ts` `qk`. Pattern: `src/api/<domain>.ts` → `src/hooks/<domain>/useXxx.ts` → component.
- **Env:** `src/config/env.ts` `required()` per service; add `NEXT_PUBLIC_REVIEW_API_URL`.
- **Forms:** react-hook-form + zod + `@hookform/resolvers`; `src/lib/formErrors.ts`, `src/components/shared/form-field.tsx`, `submit-button.tsx`.
- **UI:** shadcn/ui `base-nova`, `@base-ui/react`, Tailwind v4 tokens in `src/app/globals.css`; `sonner` Toaster (`top-center`, `richColors`); `lucide-react`; `recharts`; `framer-motion`; `next-themes`.
- **Workspace pattern:** `src/components/shared/channel-workspace-layout.tsx` — a full‑height left workspace nav; the app sidebar collapses to a rail on `WORKSPACE_ROUTE_PREFIXES` (already includes `/reviews`).
- **Product analytics:** `src/lib/analytics-events.ts` `trackEvent(name, props)` → analytics-service `POST /analytics/events`.
- **No tests / E2E / a11y tooling.**

### 2.2 `sendlo-admin` (Super Admin) — adopt as‑is
- **Vite 8 + React 19 + react-router-dom 7**, TS, **npm**, lint `oxlint`.
- Routing: `src/router.tsx` `createBrowserRouter`; guards `ProtectedRoute` + `PermissionRoute code="x.read"`; layout `AppShell`.
- **HTTP:** axios `apiClient` (`src/api/client.ts`), base `VITE_ADMIN_API_BASE_URL` (`…/api/v1/admin`). Single‑flight refresh; `window` event `sendlo-admin:unauthorized`. Unwrappers `unwrap / unwrapNullable / unwrapVoid / unwrapPage`. `toApiError` → `ApiError`.
- **Auth:** `src/auth/AuthContext.tsx`; token in `sessionStorage` (`src/lib/token.ts`); `/me` → `{ admin, permissions: string[] }`; `hasPermission(code)`.
- **RBAC:** codes drive `src/lib/nav.ts` (sidebar) + `router.tsx` (routes).
- **UI:** shadcn/ui, Tailwind v4, `geist`; richer `src/components/ui/*` (dialog, tabs, select, table, skeleton, switch, sheet, dropdown-menu, alert). `GenericResourceTable`, `Pagination`, `ErrorState`, `PlaceholderPage`.
- Charts: hand‑rolled SVG in `src/features/dashboard/*` (no `recharts`).
- **No tests / E2E / a11y tooling.**

### 2.3 New collector app — proposed
- **Next.js 15 (App Router) + React 19 + TS**, **npm**, standalone repo `products/sendlo-collector` (or a package in a monorepo if one is later adopted).
- Reuse **only**: Tailwind v4 token block from `Sendlo/src/app/globals.css`, `sonner`, `lucide-react`, `zod`.
- Its own tiny HTTP helper: a `fetch` wrapper with **no auth branch**, envelope unwrap, `CollectorApiError`.
- TanStack Query for the step data + mutations, or plain `fetch` + `useReducer` state machine (either is acceptable; Query is recommended for the GET‑restore + retry semantics).
- **Rationale for a separate app (not a route group in `Sendlo`):** anonymous customer traffic must not download the authed console bundle; the collector deploys to a different domain with a different risk profile, different CSP, no auth provider tree, and PH‑1‑B‑tuned upstream timeouts. A `Sendlo` `(collector)` route group with host‑routing middleware is a viable fallback if a second deploy target is genuinely unavailable — documented in §22.

---

## 3. Current Review Service architecture (as it affects the frontend)

- **Three API surfaces, deliberately separate** (`review-service/app/api/router.py`):
  - `console` — `/api/v1/review/*` — creator JWT — default gateway vhost.
  - `public` — `/api/v1/r/*` — **no auth**, per‑IP fixed‑window rate limits — **`sendlo.one` vhost only**.
  - `internal` — `/api/v1/internal/*` — `ADMIN_SERVICE_CREDENTIAL` — **no Nginx location** (internal network only).
- **Server‑owned session state machine** (audit §3.1.4). The client supplies a rating value and free text only — never a state. Re‑POSTing to skip a step → **409**. Terminal steps are replay‑idempotent (`already_*`).
- **Rating routing is server‑side:** `rating >= 4` → `GOOGLE`; `1–3` → `PRIVATE`. `google_route_min_rating` in the landing payload is **UI hint only**.
- **AI generation** (RC‑4 / AI‑1): explicitly customer‑triggered, guarded by a per‑session Redis lock (`review-gen:{session_id}`, TTL ≈ 85 s), per‑session success cap **3**, attempt ceiling **10**, per‑IP 10/min + per‑session 3/300 s. Provider failure → **502**, session untouched. Runs a provider fallback chain (chain budget 45 s) — PH‑1‑B raised the `sendlo.one` Nginx `proxy_read_timeout` for `POST /r/{token}/review` so the browser doesn't 504 mid‑chain.
- **Events** are written to a transactional outbox and published by a worker — the frontend never sees them; they are listed only so product analytics doesn't duplicate them (§17).
- **Retention (RC‑7):** customer free‑text and weak identifiers are redacted from aged sessions. Any future owner content screen (GAP‑3) must render `[redacted]` gracefully.
- **Analytics (RC‑6)** is computed live from operational tables and is **content‑free** by construction (counts / categories / booleans / ratios / ISO dates only).

---

## 4. Integration architecture

```
                         ┌─────────────────────────────────────────────┐
 Customer (mobile)  ──▶  │  sendlo.one  (Nginx vhost)                   │
   scans QR              │   location /            → collector app  (NEW deploy — GAP/deployment)
   /r/{token}            │   location /api/v1/r    → review-service (public API, no auth)
                         └─────────────────────────────────────────────┘
                                     │ same-origin fetch, no CORS
                                     ▼
                             review-service (public)

 Business Owner  ──▶  app.sendlo.app (Sendlo Next.js)  ──▶  api.sendlo.app/api/v1/review/*  (creator JWT)
                                                              │
                                                              ▼
                                                        review-service (console)

 Super Admin     ──▶  admin.sendlo.app (sendlo-admin)  ──▶  api.sendlo.app/api/v1/admin/review/*  (admin JWT + RBAC)
                                                              │  ★ DOES NOT EXIST — GAP-1
                                                              ▼
                                                        admin-service  ──(ADMIN_SERVICE_CREDENTIAL)──▶  review-service /internal/review/*
```

- **Collector ↔ review public API:** same origin (`sendlo.one`) → **no CORS, no auth, no BFF**. `NEXT_PUBLIC_REVIEW_PUBLIC_BASE_URL` defaults to `""` (relative) in production; an absolute URL only for local dev.
- **Console ↔ review console API:** the console already calls `api.sendlo.app`; add `NEXT_PUBLIC_REVIEW_API_URL=https://api.sendlo.app/api/v1`, call `apiRequest(env.reviewApiUrl, "/review/…")`. CORS already handled for the console origin (same as every other domain).
- **Admin ↔ review:** **must** go through admin-service. Frontend calls `apiClient` (`/api/v1/admin/review/*`). admin-service holds the credential and forwards to `/internal/review/*`. Until GAP‑1 lands, the Super Admin screens are built against the **proposed** contract and shipped disabled behind a feature flag.

---

## 5. Persona definitions

| Persona | AuthN | Credential source | Scope | Primary device | Key needs |
|---|---|---|---|---|---|
| **Reviewer (customer)** | none | opaque `public_token` (URL) + `session_token` (issued by `POST /r/{token}/session`, held in `sessionStorage`) | exactly one session | **mobile** (QR scan) | fast, forgiving, one‑handed, resumable, honest about "not posted to Google" |
| **Business Owner (Creator)** | yes | creator JWT (auth-service login in `Sendlo`) | **only businesses they own** (server‑enforced; not‑owned → 404) | desktop primary, mobile usable | set up campaigns + QR, tune questionnaires/context, watch RC‑6 funnel, (later) read the reviews |
| **Super Admin** | yes | admin JWT (admin-service login in `sendlo-admin`) + **permission code** | platform‑global config | desktop | curate the AI provider chain, global catalog + questionnaires, super‑admin context overrides — all audited |

Anti‑personas: no "staff/agent" role, no per‑business team members, no end‑customer account. The collector must work with zero accounts.

---

## 6. Route architecture

### 6.1 Customer collector (`sendlo.one`, new Next.js app)

| Route | Layout | Auth | Lazy | Error boundary | Purpose | Mobile |
|---|---|---|---|---|---|---|
| `/r/[token]` | `CollectorLayout` | none | route‑level | segment boundary → C‑09/C‑10/C‑11/C‑12 | landing + rating (C‑01) | primary |
| `/r/[token]/services` | `CollectorLayout` | none | yes | boundary | service selection (C‑02) | primary |
| `/r/[token]/questions` | `CollectorLayout` | none | yes | boundary | questionnaire (C‑03) | primary |
| `/r/[token]/your-words` | `CollectorLayout` | none | yes | boundary | customer words (C‑04) | primary |
| `/r/[token]/review` | `CollectorLayout` | none | yes | boundary | generate/edit/copy/handoff (C‑05, C‑06) | primary |
| `/r/[token]/feedback` | `CollectorLayout` | none | yes | boundary | private feedback (C‑07) | primary |
| `/r/[token]/done` | `CollectorLayout` | none | yes | boundary | thank‑you (C‑08) | primary |
| `/r/not-found` (+ 404 render on `/r/[token]`) | minimal | none | — | — | unknown token (C‑11) | primary |

- **Step guarding:** on entering any step, read `session_token` from `sessionStorage[token]`; call the branch‑appropriate GET (`/questionnaire`, `/review`, `/review/handoff`, or on 410 → expired screen). If the server state is behind the requested step, **redirect** to the correct step. If ahead, allow (idempotent). This makes browser refresh and back/forward safe. (**GAP‑6** would let this be one call.)
- **No breadcrumbs.** A slim step progress indicator instead (`Rating → Details → Your review`).
- Route segments (not query‑param steps) so the browser back button and refresh behave and each step can be a code‑split chunk.

### 6.2 Business Owner (`Sendlo`, `src/app/(protected)/reviews/`)

`/reviews` renders inside `ChannelWorkspaceLayout` (the app sidebar collapses to a rail, matching `/instagram`). Un‑comment the `Reviews` nav item in `src/components/layout/nav-items.ts`.

| Route | Screen | Notes |
|---|---|---|
| `/reviews` | O‑01 home / business picker | default landing; persists last business id in `localStorage` |
| `/reviews/businesses/new` | O‑02 create | |
| `/reviews/businesses/[businessId]` | O‑02 edit + tabbed detail | tabs: Overview · Locations · Services · Questionnaires · Context |
| `/reviews/businesses/[businessId]/locations` (+ `/new`, `/[locationId]`) | O‑03 | |
| `/reviews/businesses/[businessId]/locations/[locationId]/campaigns` (+ `/new`, `/[campaignId]`) | O‑04, O‑05 | campaign detail has QR + link tab |
| `/reviews/businesses/[businessId]/services` | O‑06 adopt‑list | needs GAP‑5 |
| `/reviews/businesses/[businessId]/services/[serviceId]/questionnaire` (+ `/[versionId]`) | O‑07, O‑08 | |
| `/reviews/businesses/[businessId]/context` | O‑09 | |
| `/reviews/analytics` | O‑10 | business + scope + period filters in the URL query |
| `/reviews/inbox` | O‑11 | ~~feature‑flagged off until GAP‑3~~ **GAP‑3 shipped** as `GET /review/reviews` / `GET /review/feedback` (see Re-baseline) |

- Layout: `(protected)/reviews/layout.tsx` — the workspace nav + an `<ErrorBoundary>` + a `Suspense` skeleton.
- Every data route uses React Query; mutations `invalidateQueries` the relevant `qk.review*` keys.
- Deep links must resolve or 404 within the workspace (not the app 404).

### 6.3 Super Admin (`sendlo-admin`, `src/pages/review/`) — **blocked by GAP‑1/GAP‑2**

| Route | Page | Permission (proposed) |
|---|---|---|
| `/review/ai-providers` | A‑01 | `review_ai.read` (view) / `review_ai.manage` (save) |
| `/review/catalog` | A‑02 | `review_catalog.read` / `review_catalog.manage` |
| `/review/catalog/services/[serviceId]/questionnaire` | A‑03 | `review_catalog.manage` |
| `/review/businesses/[businessId]/context` | A‑04 | `review_context.manage` |

Add entries to `src/lib/nav.ts` (permission‑gated → hidden if missing) and `src/router.tsx` (`PermissionRoute`). Until GAP‑1/2, each page renders `<PlaceholderPage title="Review Collector — pending backend" />` behind `VITE_FEATURE_REVIEW_ADMIN`.

---

## 7. Customer experience

### 7.1 Flow (server‑state‑driven)

```
GET /r/{token}                     → C-01 landing (business, campaign, area)     [404→C-11, 410→C-09]
  POST /r/{token}/session          → session_token → sessionStorage[token]
  POST /r/{token}/rating {rating}  → route
        route=GOOGLE (4-5★) ───────────────────────────────────────────────┐
        route=PRIVATE (1-3★) ──▶ C-07 feedback                             │
                                   POST /r/{token}/feedback {text}         │
                                   → PRIVATE_FEEDBACK_SUBMITTED → C-08 done │
                                                                            ▼
  GET  /r/{token}/services                → C-02 (list catalog services)
  POST /r/{token}/services {service_ids}  → SERVICE_SELECTED
  GET  /r/{token}/questionnaire           → C-03 (pinned questions)
  POST /r/{token}/answers {answers}       → ANSWERING  (repeat)
  POST /r/{token}/questionnaire/complete  → QUESTIONNAIRE_COMPLETED
  POST /r/{token}/words {text}            → REVIEW_COLLECTED → C-04 done, advance to C-05
  POST /r/{token}/review {session_token}  → GeneratedReviewResponse (generating… → ready | failed)
     PUT  /r/{token}/review/text {text}   → save edit           (optional)
     POST /r/{token}/review/regenerate    → new attempt         (optional, capped)
  POST /r/{token}/review/copy             → C-06 copied
  POST /r/{token}/review/redirect         → { google_review_url } → client navigates
  → C-08 done
```

### 7.2 Step‑by‑step UX

**C‑01 Landing + Rating**
- Show `business.name`, `campaign_name`, `location.name` / `area_served`. Do **not** show ids or tokens.
- On first mount: `GET /r/{token}` (landing) then immediately `POST /r/{token}/session` (so the `session_token` exists before the user rates). If a `session_token` already sits in `sessionStorage[token]`, reuse it and probe state (see restore, §7.4).
- Rating control: five large touch targets (≥ 44 px), `role="radiogroup"` labelled "How was your experience?".
- On rating select → `POST /r/{token}/rating`. Response `route` decides navigation: `GOOGLE`→`/services`, `PRIVATE`→`/feedback`.
- **Progress indicator:** step 1 of 3.
- **Back/next:** no back from C‑01. After rating, the rating is locked server‑side (409 on re‑submit) — the UI must not offer "change rating"; instead "start over" spawns a fresh session.

**C‑02 Service selection** (GOOGLE only)
- `GET /r/{token}/services`. If `services` is empty → skip to C‑03 only if the backend allows a no‑service questionnaire; otherwise show C‑02 empty state "The business hasn't set up services yet" and a "Continue" that calls `POST /services` with `[]` → if 422, fall back to the private/words path per backend behaviour. (Backend requires ≥ 1 service for the GOOGLE questionnaire; empty catalog is an owner setup gap — surface it plainly.)
- Multi‑select list (checkbox group). "Continue" → `POST /r/{token}/services { service_ids }`. 409 "Services can no longer be changed" → the session already advanced; redirect to C‑03.

**C‑03 Questionnaire**
- Render `questions` from `QuestionnaireResponse`, grouped by `service_slug`, ordered by `position`.
- Controls by `kind`: `SINGLE_SELECT` → radio group; `MULTI_SELECT` → checkbox group; `TEXT` → textarea with `max_length` counter.
- Save strategy: batch `POST /r/{token}/answers` on "Next"/section change (debounced), not per keystroke. Re‑render from the returned `QuestionnaireResponse` (authoritative `answered_count`, `required_remaining`).
- "Submit" enabled only when `required_remaining === 0`; calls `POST /r/{token}/questionnaire/complete`. 409 → treat as already complete, advance.
- Progress: "step 2 of 3" + `answered_count / question_count`.

**C‑04 Your words**
- Textarea (autosize), counter to 5000, `POST /r/{token}/words { text }`. `already_collected` → advance silently. On success → C‑05.

**C‑05 Review preview + edit**
- On mount: `GET /r/{token}/review`. If `status==="none"` → auto‑call `POST /r/{token}/review` once. If `status==="failed"` → show retry.
- **Generating state:** `role="status"` "Writing your review…" with a calm animation; no progress bar (duration is provider‑dependent, up to ~45 s). Disable navigation.
- **Ready:** show `review.effective_text` in an editable textarea (pre‑filled). "Looks good" → C‑06. "Edit" is inline (the textarea is always editable); on blur/"Save" with changes → `PUT /r/{token}/review/text` (≤ 1500). "Regenerate" shown only when `can_regenerate && regenerations_remaining > 0`; label it "Try a different version (N left)".
- **502:** "We couldn't generate a review right now." + "Try again" (`POST /r/{token}/review`) + "Write it myself" (keep the C‑04 words as the text and go straight to copy). Session is intact.
- **429 (cap):** "You've reached the limit for regenerating. Use the current version or edit it."
- **409 (lock busy):** "Still working on your review…" + auto‑retry `GET /r/{token}/review` every ~3 s for up to ~90 s.

**C‑06 Copy + Google handoff**
- `POST /r/{token}/review/copy` → write `effective_text` to clipboard (`navigator.clipboard.writeText`, fallback `execCommand`). Announce "Review copied" in a live region. Button becomes "Copied ✓" then re‑enables after a few seconds.
- "Continue to Google" → `POST /r/{token}/review/redirect` → on `{ google_review_url }` open it (`window.open(url, "_blank", "noopener")` on mobile often same tab; use `location.assign` if popups blocked). 409 (no URL configured) → hide the Google button, keep copy, show "Paste your review on Google" instructions with a manual search hint.
- `GET /r/{token}/review/handoff` on mount for restore (`copied`, `redirected`, `google_review_url_available`).
- Then → C‑08.

**C‑07 Private feedback** (PRIVATE 1–3★)
- Textarea to 4000, `POST /r/{token}/feedback { text }`. No Google URL, no "public" language. `already_submitted` → C‑08. Copy: "Your feedback goes straight to the business owner — it won't be posted publicly."

**C‑08 Completion**
- GOOGLE branch: "Thanks! Your review is ready to paste on Google." (only if not already redirected) or "Thanks for posting your review!" (neutral).
- PRIVATE branch: "Thanks for the honest feedback."
- No further actions. Focus moves to the heading.

### 7.3 Cross‑cutting customer behaviours

| Behaviour | Rule |
|---|---|
| Progress indicators | 3‑step bar (`Rating · Details · Review`); questionnaire adds `answered/total` |
| Back / Next | Next = explicit button. Back = browser back or an in‑app "Back" that never violates the state machine (a step the server has passed is read‑only on return) |
| Browser refresh | Re‑hydrate from `sessionStorage[token]` + a branch GET; land on the correct step |
| Session restore | See §7.4 |
| Duplicate submission | Buttons disable on submit; terminal endpoints are idempotent (`already_*`) — treat as success, advance |
| Expired session (410 `SESSION_EXPIRED`) | Full‑screen C‑10 "This link timed out" + "Start over" → new `POST /session`, back to C‑01 |
| Inactive campaign (410 `CAMPAIGN_INACTIVE`) | Full‑screen C‑09 "This review page is no longer active." No retry |
| Invalid token (404) | C‑11 "We couldn't find that review page." |
| Rate limited (429) | C‑12 inline `role="alert"` "You're going a bit fast — try again in a moment." Disable the action ~10 s |
| Generation timeout / failure | See C‑05 502/409 handling |
| Offline (fetch status 0) | Non‑blocking banner "You're offline — we'll retry." Auto‑retry with backoff; queue nothing destructive |

### 7.4 Session restore algorithm
```
onEnterStep(step):
  token   = params.token
  session = sessionStorage.getItem("review:" + token)
  if !session: goto C-01 (and create a fresh session there)
  try:
    if branch unknown:  probe = GET /r/{token}/review/handoff  → if 200 → GOOGLE terminal-ish
                        else GET /r/{token}/questionnaire      → 200 → GOOGLE mid-flow
                        else (409 "rating before questionnaire") → PRIVATE or pre-rating
    map server state → canonical step
    if canonicalStep != step: redirect(canonicalStep)
  catch 410 SESSION_EXPIRED: goto C-10
  catch 410 CAMPAIGN_INACTIVE: goto C-09
  catch 404: clear sessionStorage; goto C-11
```
(**GAP‑6 has shipped**: `GET /r/{token}/session?session_token=` → `{ state, rating, route, google_review_url }` — use it instead of probing; see Re-baseline.)

---

## 8. Business owner experience

### 8.1 Capability map (all backend‑backed unless noted)

| Capability | Backend support | Endpoint | UI (screen) | AuthZ | Empty state | Loading | Destructive confirm | Audit |
|---|---|---|---|---|---|---|---|---|
| Create/edit/delete business | ✅ | `/review/businesses/*` | O‑02 | creator JWT + ownership | "Create your first business" | form/card skeleton | delete = type business name | server events only |
| Pick niche | ⚠️ partial | `niche_id` on business; **no list — GAP‑5** | O‑02 | — | — | — | — | — |
| Business context (owner layer) | ✅ | `GET/POST /review/businesses/{id}/context`, `/context/{v}/activate` | O‑09 | ownership | prefilled empty form | skeleton | re‑activate confirm | server records `created_by_user_id` |
| See super‑admin context layer | ✅ (read) | same GET (`active_super_admin`) | O‑09 read‑only panel | ownership | "No super‑admin overrides" | — | — | — |
| Locations CRUD | ✅ | `/review/…/locations/*` | O‑03 | ownership | "Add a location" | table skeleton | delete confirm; deactivate warning | — |
| Campaigns CRUD | ✅ | `/review/…/campaigns/*` | O‑04 | ownership | "Create a campaign" | table skeleton | delete confirm; deactivate warning | — |
| Activate / deactivate campaign | ✅ | `POST …/campaigns/{id}/activate|deactivate` | O‑04 toggle | ownership | — | inline spinner | deactivate → "customers will see a 'no longer active' page" | — |
| QR image | ✅ | `GET …/campaigns/{id}/qr?format=png|svg` | O‑05 | ownership | disabled if inactive | image skeleton | — | nothing stored |
| Public link | ✅ | `public_review_url` in `CampaignResponse` | O‑05 | — | — | — | — | — |
| Service adopt‑list | ✅ | `GET/PUT /review/businesses/{id}/services` | O‑06 | ownership | "No niche set" → O‑02 | list skeleton | unsaved‑changes guard | — |
| Questionnaire: view drafts / generate / open / publish / discard | ✅ | `questionnaire-drafts` (+ `/publish`, `/discard`) | O‑07/08 | ownership | "Generate your first draft" | generation progress (seconds) | publish = "replaces the live questionnaire"; discard confirm | server records provider/model/hash |
| Questionnaire: preview the **published** version (no draft, no session) | ❌ | **GAP‑4** | O‑07 "Live version" tab (blocked) | — | — | — | — | — |
| Questionnaire version history | ✅ (via draft list `status`) | `GET questionnaire-drafts` | O‑07 history | ownership | — | list skeleton | — | — |
| RC‑6 analytics: overview / funnel / campaigns / timeseries / ratings / services | ✅ | `GET /review/analytics/*` | O‑10 | ownership | "No data in this range" | chart skeletons | — | read‑only, content‑free |
| Read generated reviews / private feedback text / respond | ❌ | **GAP‑3** | O‑11 (feature‑flagged off) | — | "Coming soon" | — | — | — |
| Notification / delivery config | ❌ (no review‑specific notification settings surfaced to console) | — | — | — | — | — | — | — |

### 8.2 Screen specs (selected)

**O‑01 Reviews home**
- `GET /review/businesses`. If none → big CTA. If ≥ 1 → business switcher (persist selection) + a compact `GET /review/analytics/overview` (last 7 days) tile row (sessions started, reviews collected, reviews copied, google redirects, positive %). Deep links into O‑04/O‑10.

**O‑04 Campaign editor**
- Fields: `name`, `campaign_type` (select: Reception/Billing/Staff/WhatsApp/Other), `google_review_url` (optional override; helper: "Falls back to the location's Google URL"), `settings` (advanced/collapsed JSON or hidden until a schema exists — GAP‑7).
- Detail tabs: **General** · **QR & Link** (O‑05) · **Activity** (`GET /review/analytics/campaigns` filtered to this campaign).
- `effective_google_review_url` shown read‑only ("What customers will be sent to").

**O‑05 QR & Link**
- `<img src>` cannot carry a JWT header; fetch the QR with `apiRequest` returning a blob (add a `responseType: "blob"` branch to `interceptor.ts`) → `URL.createObjectURL`. Offer PNG + SVG download and a "Copy public link" (`public_review_url`). Print stylesheet for a table‑tent.

**O‑07 Questionnaire (per service)**
- Left: draft list (`version`, `status`, `generated_by`, `generation_model`, `generated_at`). Right: selected draft's questions (read‑only preview from `DraftVersionResponse.questions`).
- Actions: "Generate draft" (optional `objective` textarea) → shows a progress state (can take seconds) → new draft selected. "Publish" (confirm) → `POST …/{v}/publish`; on success toast "Live questionnaire updated. In‑progress customer sessions keep the previous version." "Discard" (confirm).
- **No inline question editing** — the backend only supports AI‑generate → publish/discard. Do not build a manual editor.

**O‑10 Analytics**
- Filter bar: business (required), scope = All / by campaign / by location, period (`last_7_days` default; presets + custom range; block > 366 days client‑side with the same message the API returns).
- Tabs: Overview (KPI tiles + deltas), Funnel (stage bars + step %), Campaigns (table, sortable), Trends (timeseries line — one `metric` at a time from `TIMESERIES_METRICS`; fetch the allowed list lazily by making one call and reading the 422 message, or hardcode from docs and keep in sync), Ratings (distribution bar + average + positive %), Services (table).
- All content‑free; never render a customer name/quote (there are none in the payload).

---

## 9. Super Admin experience

> **Every screen here is blocked by GAP‑1 (admin-service proxy) + GAP‑2 (RBAC codes).**
> Build against the proposed contract; ship disabled behind `VITE_FEATURE_REVIEW_ADMIN`
> until the backend phase lands. This section is the spec the backend phase should target.

### 9.1 A‑01 AI provider chain (`/review/ai-providers`)
- **Data:** `GET /api/v1/admin/review/ai/providers` → `{ providers: [{ id, provider, model, enabled, priority }] }` (proxied from `/internal/review/ai/providers`).
- **Editor:** an ordered list (drag or up/down) of rows: `provider` (text, ≤ 16), `model` (text, ≤ 128), `enabled` (switch). **`priority` is derived from list order** (0 = top = default/first tried) — do not expose a raw number field; compute `priority: index` on save. Max **16** rows.
- **Save:** `PUT` the **entire** array (atomic replace). Confirm dialog: "This replaces the whole provider chain. `priority 0` is the default provider."
- **Never** render or accept an `api_key` field — the API rejects it (422). Show a static note: "API keys are configured as backend environment secrets."
- **Validation surfacing:** 422 → map `errors[].field` to the offending row.
- **Health:** optionally show `GET /review/health.ai_generation` as a "Generation ready: yes/no (configuration only)" badge.
- **Empty:** "No providers configured — the built‑in template generator is used."
- **Audit:** admin-service must write an audit‑log entry on `PUT` (GAP‑1 requirement).

### 9.2 A‑02 Catalog — niches & services (`/review/catalog`)
- `PUT /api/v1/admin/review/catalog` bulk‑upserts one niche + its services + published question‑set versions (`CatalogUpsertRequest`). Build a structured editor (niche fields; services list with slug/name/description/position). Read side: `GET /api/v1/admin/review/catalog` (**GAP‑1** — add a read endpoint; `/internal` currently only has `PUT`).
- Confirm: "Publishing a new question‑set version does not disturb in‑progress sessions."

### 9.3 A‑03 Global questionnaire drafts (`/review/catalog/services/[serviceId]/questionnaire`)
- Same shape as O‑07 but global: `POST/GET .../admin/review/catalog/services/{id}/questionnaire-drafts` (+ `/{v}`, `/publish`, `/discard`). `GenerateAdminDraftRequest { objective?, context: BusinessContextContent }` — expose an "AI context" form (brand tone, terminology, emphasize/avoid, etc.).

### 9.4 A‑04 Super‑admin business context override (`/review/businesses/[businessId]/context`)
- `PUT /api/v1/admin/review/businesses/{id}/context` with `BusinessContextContent` → creates + activates a `SUPER_ADMIN` version, records `created_by_admin_id`.
- Needs a **business lookup** (`GET /api/v1/admin/review/businesses` — **GAP‑1**), reachable from the Users detail sheet or a dedicated list.
- Warn: "Super‑admin context takes precedence over the owner's when they conflict."

### 9.5 Explicitly NOT built (backend has no support)
- Model discovery / listing available models per provider.
- Provider connectivity "test" button (no test endpoint; `ai_generation` health is config‑only).
- Cost / billing / token‑spend dashboards.
- Per‑business AI provider selection (the chain is global).
- Manual question editing (generate → publish/discard only).

---

## 10. UI component architecture

### 10.1 Collector app (new)
```
app/
  layout.tsx                      // <html>, tokens, <Toaster>, no auth tree
  r/[token]/
    layout.tsx                    // CollectorLayout: header, StepProgress, <ErrorBoundary>
    page.tsx                      // C-01
    services/page.tsx             // C-02
    questions/page.tsx            // C-03
    your-words/page.tsx           // C-04
    review/page.tsx               // C-05 + C-06
    feedback/page.tsx             // C-07
    done/page.tsx                 // C-08
    error.tsx                     // maps CollectorApiError → C-09/C-10/C-11/C-12
  not-found.tsx                   // C-11
components/
  StarRating.tsx  StepProgress.tsx  QuestionField.tsx (Single/Multi/Text)
  ReviewEditor.tsx  CopyButton.tsx  GoogleHandoffButton.tsx
  CharCounter.tsx  StickyActionBar.tsx  FullScreenMessage.tsx  OfflineBanner.tsx
lib/
  collectorClient.ts              // fetch wrapper, envelope unwrap, CollectorApiError
  session.ts                      // sessionStorage read/write keyed by token
  stateMachine.ts                 // SessionState → canonical step, guard/redirect
  analytics.ts                    // FE-safe event fire (see §17)
```

### 10.2 Console (`Sendlo`) — additions
```
src/api/review.ts                 // all /review/* endpoint fns (mirror src/api/analytics.ts style)
src/types/review.ts               // Business, Location, Campaign, Context, ServiceOffering, Draft, Analytics*
src/lib/queryKeys.ts              // extend `qk` with review* keys
src/hooks/review/                 // useBusinesses, useBusiness, useCreateBusiness, useLocations, useCampaigns,
                                  // useCampaignQr, useServiceOfferings, useSetServiceOfferings,
                                  // useQuestionnaireDrafts, useGenerateDraft, usePublishDraft,
                                  // useBusinessContext, useSaveContext, useActivateContextVersion,
                                  // useReviewAnalyticsOverview/Funnel/Campaigns/Timeseries/Ratings/Services
src/components/reviews/           // BusinessForm, LocationForm, CampaignForm, QrPanel, ServiceToggleList,
                                  // QuestionnaireDraftList, QuestionnairePreview, ContextForm, AnalyticsFilters,
                                  // FunnelChart, RatingDistribution (recharts)
src/app/(protected)/reviews/**    // routes per §6.2
```
- Add missing `src/components/ui/*` via `npx shadcn add dialog tabs select textarea radio-group progress skeleton alert-dialog` (or the `base-nova` equivalents). Keep them in `components/ui/` per `components.json` aliases.

### 10.3 Admin (`sendlo-admin`) — additions (behind flag)
```
src/api/review.ts                 // admin proxy endpoint fns (GAP-1 contract)
src/types/review.ts
src/features/review/hooks.ts
src/pages/review/AiProvidersPage.tsx  CatalogPage.tsx  CatalogQuestionnairePage.tsx  BusinessContextPage.tsx
src/lib/nav.ts                    // + review nav items (permission-gated)
src/router.tsx                    // + PermissionRoute entries
```
Reuse `GenericResourceTable`, `Pagination`, `dialog`, `switch`, `tabs`, `ErrorState`, `PlaceholderPage`.

---

## 11. Design system reuse

| Token / pattern | Source | Collector | Console | Admin |
|---|---|---|---|---|
| Color tokens (`--primary #0092FE`, `--destructive`, `--success`, `--radius 10px`, dark `.dark`) | `Sendlo/src/app/globals.css` | copy the `:root` + `.dark` block | already present | already present (geist font) |
| Typography | system stack + (admin) Geist | system stack, large base (16–18 px) for mobile | existing | existing |
| Buttons | shadcn `button` (`base-nova`) | copy | existing | existing |
| Forms / fields | `components/shared/form-field.tsx`, RHF+zod | lightweight (mostly single inputs) | reuse | reuse |
| Cards | shadcn `card` | for step containers | reuse | reuse |
| Tables | (console: none yet) / (admin: `ui/table`, `GenericResourceTable`) | n/a | **add** `ui/table` | reuse |
| Dialogs | (console: none) / (admin: `ui/dialog`) | confirm‑less; use inline | **add** `ui/dialog` + `alert-dialog` | reuse |
| Tabs | (admin: `ui/tabs`) | n/a | **add** `ui/tabs` | reuse |
| Badges / status | `components/shared/status-pill.tsx`, `ui/badge` | minimal | reuse | reuse |
| Alerts / banners | `components/shared/error-banner.tsx` | `FullScreenMessage`, `OfflineBanner` | reuse | `ui/alert` |
| Empty states | `components/shared/empty-panel.tsx` | custom terminal screens | reuse | `PlaceholderPage` |
| Skeletons | (console: `full-screen-spinner` only) | inline shimmer | **add** `ui/skeleton` | reuse |
| Charts | `recharts` (console) / SVG (admin) | none | `recharts` (funnel, ratings, timeseries) | reuse SVG helpers |
| Toaster | `sonner` `top-center richColors` | same | existing | existing (`ui/sonner`) |
| Icons | `lucide-react` | same | existing | existing |
| Mobile breakpoints | Tailwind defaults (`sm 640`, `md 768`, `lg 1024`) | design ≤ `sm` first | existing | existing |

**Review Collector UI pattern rules:**
- One primary action per screen, in a **sticky bottom action bar** on mobile.
- Errors are inline and specific; never show raw `errors[].message` from a provider — map to the taxonomy (§15).
- Loading = skeleton of the eventual layout, not a bare spinner (except full‑screen route transitions).
- Generation = a distinct "working" state with reassuring copy, `role="status"`, no fake progress bar.

---

## 12. API contract mapping

The authoritative inventory is **audit §3** (P1–P17 public, console tables, internal tables). This section maps each UI action to its call, cache key, and idempotency handling.

### 12.1 Collector (public) — `collectorClient(path, { method, body })`, base = `NEXT_PUBLIC_REVIEW_PUBLIC_BASE_URL` (`""` in prod)

| UI action | Call | Cache | Idempotency / retry |
|---|---|---|---|
| Load landing | `GET /r/{t}` | Query `["landing", t]`, `staleTime: Infinity` | safe to retry; 404→C‑11, 410→C‑09 |
| Start session | `POST /r/{t}/session` | — | if `sessionStorage[t]` exists, skip; never create twice per mount |
| Submit rating | `POST /r/{t}/rating {session_token, rating}` | invalidate landing/state | 409 → "already rated" → probe state, navigate to correct step |
| List services | `GET /r/{t}/services` | Query `["services", t]` | retry safe |
| Select services | `POST /r/{t}/services {session_token, service_ids}` | set `["questionnaire", t]` from response | 409 locked → redirect to `/questions` |
| Get questionnaire | `GET /r/{t}/questionnaire?session_token=` | Query `["questionnaire", t]` | retry safe; 409 no‑service → `/services` |
| Submit answers | `POST /r/{t}/answers {session_token, answers}` | set `["questionnaire", t]` from response | upsert; re‑submitting same answer is fine |
| Complete questionnaire | `POST /r/{t}/questionnaire/complete {session_token}` | invalidate questionnaire | 409 → already complete → advance |
| Submit words | `POST /r/{t}/words {session_token, text}` | — | `already_collected:true` → advance |
| Generate review | `POST /r/{t}/review {session_token}` | set `["review", t]` | `already_generated:true` → no‑op; 502 → retry button; 409 lock → poll `GET /r/{t}/review` |
| Get review | `GET /r/{t}/review?session_token=` | Query `["review", t]`, poll while `status` transient | retry safe |
| Regenerate | `POST /r/{t}/review/regenerate {session_token}` | set `["review", t]` | gated on `regenerations_remaining` |
| Save edit | `PUT /r/{t}/review/text {session_token, text}` | set `["review", t]` | debounce; last‑write‑wins server‑side |
| Copy | `POST /r/{t}/review/copy {session_token}` | invalidate `["handoff", t]` | every call re‑emits `review.review_copied` — that's expected |
| Redirect | `POST /r/{t}/review/redirect {session_token}` | invalidate `["handoff", t]` | 409 no‑URL → copy‑only mode |
| Handoff state | `GET /r/{t}/review/handoff?session_token=` | Query `["handoff", t]` | retry safe |
| Submit private feedback | `POST /r/{t}/feedback {session_token, text}` | — | `already_submitted:true` → C‑08 |

### 12.2 Console — `apiRequest(env.reviewApiUrl, "/review/…")`

| UI action | Call | `qk` key (proposed) |
|---|---|---|
| List businesses | `GET /review/businesses` | `qk.reviewBusinesses` |
| Business detail | `GET /review/businesses/{id}` | `qk.reviewBusiness(id)` |
| Create / update / delete business | `POST` / `PATCH` / `DELETE /review/businesses[/{id}]` | invalidate `reviewBusinesses` |
| Locations | `GET/POST /review/businesses/{id}/locations`, `GET/PATCH/DELETE /review/locations/{lid}` | `qk.reviewLocations(businessId)` |
| Campaigns | `GET/POST /review/locations/{lid}/campaigns`, `GET/PATCH/DELETE /review/campaigns/{cid}`, `POST …/{cid}/activate|deactivate` | `qk.reviewCampaigns(locationId)` |
| QR | `GET /review/campaigns/{cid}/qr?format=png|svg` (blob) | `qk.reviewCampaignQr(cid, fmt)` |
| Service offerings | `GET/PUT /review/businesses/{id}/services` | `qk.reviewServiceOfferings(businessId)` |
| Questionnaire drafts | `GET/POST /review/businesses/{id}/services/{sid}/questionnaire-drafts`, `GET …/{v}`, `POST …/{v}/publish|discard` | `qk.reviewQuestionnaireDrafts(businessId, serviceId)` |
| Business context | `GET/POST /review/businesses/{id}/context`, `POST …/context/{v}/activate` | `qk.reviewContext(businessId)` |
| Analytics | `GET /review/analytics/{overview|funnel|campaigns|timeseries|ratings|services}` + query | `qk.reviewAnalytics(kind, businessId, scope, period, from, to, metric?)` |

### 12.3 Admin — `apiClient` `/api/v1/admin/review/*` (**GAP‑1 contract**)

| UI action | Proposed call |
|---|---|
| Get AI providers | `GET /api/v1/admin/review/ai/providers` |
| Save AI providers | `PUT /api/v1/admin/review/ai/providers { providers: [...] }` |
| Get / upsert catalog | `GET / PUT /api/v1/admin/review/catalog` |
| Global questionnaire drafts | `… /api/v1/admin/review/catalog/services/{id}/questionnaire-drafts` (+ `/{v}`, `/publish`, `/discard`) |
| List review businesses | `GET /api/v1/admin/review/businesses` |
| Super‑admin context | `PUT /api/v1/admin/review/businesses/{id}/context` |

**Do not invent frontend contracts.** Anything above marked GAP is a spec for the backend, not something the frontend may stub against a fake server.

---

## 13. Authentication / authorization

### 13.1 Collector
- **No authentication.** Identity = `public_token` (URL) + `session_token` (body). `session_token` is a **bearer capability** — treat it like a password: keep it in `sessionStorage` (not `localStorage`, not a cookie, not the URL after the first navigation), never log it, never send it to analytics.
- No JWT, no refresh, no login. The app has no auth provider tree.

### 13.2 Console
- Reuse the existing creator‑JWT flow verbatim. `apiRequest(..., { auth: true })` attaches `Authorization: Bearer` and handles refresh + the single 401 retry.
- Route guard: `(protected)/reviews/layout.tsx` inherits the `(protected)` redirect. No per‑route role checks — any authenticated creator may use `/reviews`; the backend enforces per‑business ownership (not‑owned → 404, render as "not found in your account").
- `403 USAGE_LIMIT_EXCEEDED` (`errors[0].message === "limit_exceeded"`): if a plan gate is ever added to review‑service, show the existing `capability-error-panel` / upgrade CTA. None exists today.

### 13.3 Admin
- Reuse `AuthContext` + `PermissionRoute`. New permission codes (**GAP‑2**): `review_ai.read`, `review_ai.manage`, `review_catalog.read`, `review_catalog.manage`, `review_context.manage`.
- Sidebar entries in `lib/nav.ts` are **hidden** (not disabled) when the permission is absent.
- **UI gating is never the security boundary** — admin-service must enforce the same codes on every proxied route and write an audit entry.

### 13.4 Authorization matrix
See **audit §7** (full table). Summary: public = token‑bearer; console = JWT + server ownership; admin = JWT + RBAC + audit; internal = service credential (never in a browser).

---

## 14. State management

### 14.1 Collector
- **Server‑authoritative.** The UI never computes the next state; it reads `state` from each response and maps it to a step (`lib/stateMachine.ts`).
- **TanStack Query** for GETs (`landing`, `services`, `questionnaire`, `review`, `handoff`) + mutations. `staleTime: Infinity` for `landing`; short/poll for `review` while `status` is transient.
- **`sessionStorage`** holds only `{ session_token }` keyed by `review:{token}`. Nothing else persists.
- **No optimistic updates** anywhere in the collector — every step is a server transition with real validation; render from the response.
- **Request cancellation:** abort in‑flight generation polls on unmount (`AbortController` via Query's `signal`).
- **Regenerate locking:** disable the button while a `POST /review` or `/regenerate` is in flight and while `GET /review` reports a transient status; rely on the server's 409 as the backstop.
- **Duplicate‑request handling:** disable submit buttons on click; terminal endpoints are idempotent.

### 14.2 Console
- Exactly the existing pattern: `api/review.ts` (thin) → `hooks/review/*` (Query) → components. Keys centralized in `qk`.
- Mutations `invalidateQueries` the parent list key; optimistic updates **only** for cheap toggles (campaign activate/deactivate, service toggle) with rollback on error.
- Filters (analytics business/scope/period) live in the **URL search params** so views are shareable and back/forward works.
- **Do not add a new state library.** zustand stays limited to auth.

### 14.3 Admin
- `features/review/hooks.ts` with Query; `unwrap*` for envelope handling. AI‑provider editor holds a local working copy (list order = priority) and `PUT`s the whole array; disable Save until dirty; confirm dialog before `PUT`.

### 14.4 Error normalization (all three)
One helper: `normalizeError(err) → { kind, title, detail, retryable, requestId }` mapping `ApiError.status` + `errors[0].code`/`message` to the taxonomy in §15. Every screen renders from `kind`, never from a raw backend string.

---

## 15. Error handling

### 15.1 Taxonomy (map every failure to one row)

| Status / condition | `kind` | Customer message | Owner message | Admin message | Retry | Navigation |
|---|---|---|---|---|---|---|
| **400** | `bad_request` | "Something wasn't right with that. Please try again." | "Request rejected: {message}" | "Request rejected: {message}" | manual | stay |
| **401** | `unauthorized` | n/a (no auth) | (auto refresh; if it fails) "Your session ended — sign in again." | same | auto once | → `/login` on terminal |
| **403** (`FORBIDDEN`) | `forbidden` | n/a | "You don't have access to this business." → treat as not‑found | "You don't have permission for this." | none | back / hide |
| **403** (`limit_exceeded`) | `usage_limited` | n/a | "Your plan doesn't include this." + upgrade CTA | n/a | none | → billing |
| **404** | `not_found` | C‑11 "We couldn't find that review page." | "Not found in your account." | "Not found." | none | list / C‑11 |
| **409** (`CONFLICT`) | `conflict` | context‑specific ("You've already rated this" / "Still preparing your review…") → **resume**, not error | "This changed since you loaded it — refresh." | same | refresh | resync / advance |
| **410** (`CAMPAIGN_INACTIVE`) | `gone_inactive` | C‑09 "This review page is no longer active." | n/a | n/a | none | terminal |
| **410** (`SESSION_EXPIRED`) | `gone_expired` | C‑10 "This link timed out." + "Start over" | n/a | n/a | restart | new session |
| **422** (`VALIDATION_ERROR`) | `validation` | inline field errors ("Please choose at least one option") | inline field errors from `errors[].field` | inline field errors | fix | stay |
| **429** (`RATE_LIMITED`) | `rate_limited` | C‑12 "You're going a bit fast — try again in a moment." | "Too many requests — wait a moment." | same | after delay | stay, disable action |
| **502** (`EXTERNAL_SERVICE_ERROR`) | `ai_unavailable` | C‑05 "We couldn't generate a review right now." + "Try again" / "Write it myself" | n/a (owner has no AI runtime) | "Provider chain failed." | manual | stay |
| **503 / 504** | `service_unavailable` | "The service is busy. Try again shortly." | same | same | backoff | stay |
| **status 0 / network** | `offline` | `OfflineBanner`, auto‑retry | toast + retry | toast + retry | auto backoff | stay |
| **timeout** (client abort) | `timeout` | for generation → treat as `ai_unavailable`; else `offline` | same | same | manual | stay |
| **malformed body** | `malformed` | "Something went wrong. Try again." | "Unexpected server response." | same | manual | stay |

### 15.2 Rules
- **Never** display a raw provider/exception string to a customer. The 502 body is deliberately generic ("AI review generation is not available") — safe to show, but prefer the taxonomy copy.
- Always capture `metadata.request_id` / `X-Request-ID` and show it in owner/admin error UIs ("Reference: {id}") and log it (console/admin only, never in the collector for customer content).
- 409 in the collector is usually **not an error** — it means the state machine moved; resolve by re‑probing state and navigating.
- Error boundaries: collector `r/[token]/error.tsx` maps `CollectorApiError` → the right full‑screen screen; console `reviews/layout.tsx` has an `<ErrorBoundary>` with a "Something went wrong in Reviews" + reset; admin uses `ErrorState`.

---

## 16. Security

| Area | Requirement |
|---|---|
| Collector `session_token` | `sessionStorage` only; never in `localStorage`, cookies, URLs (after entry), logs, analytics, or error payloads sent anywhere. Cleared on `done` and on 404/expired. |
| Console / admin JWT | Access token in memory (console: zustand; admin: closure/sessionStorage per existing code). Refresh token: console `localStorage`/`sessionStorage` (existing); admin `sessionStorage` (existing). Do not change these tiers. |
| `ADMIN_SERVICE_CREDENTIAL` / provider API keys / DB creds | **Never** reach any frontend bundle, env var prefixed `NEXT_PUBLIC_`/`VITE_`, request header, URL, or log. The AI‑provider editor must not render or accept an `api_key` field (API returns 422). |
| Client‑supplied role flags | Never trust. `hasPermission` is a UX convenience; admin-service re‑checks every proxied call. |
| XSS | React auto‑escaping only; **no `dangsetInnerHTML`** for review text, feedback, questions, or business copy. Generated review text is rendered as plain text in a `<textarea>` / `<p>` (whitespace‑pre‑wrap), never as HTML. |
| Clipboard | `navigator.clipboard.writeText` (requires HTTPS + user gesture — the "Copy" button click satisfies this). Fallback `execCommand("copy")` from a hidden textarea. Do not auto‑copy on load. |
| URL / referrer leakage | The collector runs on `sendlo.one`; set `Referrer-Policy: strict-origin-when-cross-origin` (or `same-origin`) so `public_token` isn't leaked in the `Referer` when the customer follows the Google link. Add `rel="noopener noreferrer"` on the Google link. |
| Sensitive customer words | Customer free‑text (words, feedback, answers) is PII. The collector must not send it to product analytics, must not persist it beyond the request, and must not log it. |
| Generated review text | Not secret, but still customer‑authored — same "don't log to product analytics" rule. |
| Analytics privacy | Product events carry counts/lengths/enums only (§17). Never `session_token`, `public_token`, review text, feedback text, or answer text. |
| CSP (collector) | `default-src 'self'`; `connect-src 'self'` (same‑origin API); `img-src 'self' data: blob:`; `script-src 'self'`; `frame-ancestors 'none'`. No third‑party scripts on the collector. |
| CSP (console/admin) | Keep existing; add `connect-src` for `api.sendlo.app` only. |
| API error exposure | Show `message` + `request_id` to owners/admins; show only taxonomy copy to customers. |
| Rate‑limit feedback | Respect 429; never hammer. Disable the action and show a countdown. |
| Dependency surface (collector) | Keep it tiny: `next`, `react`, `@tanstack/react-query` (optional), `zod`, `sonner`, `lucide-react`, `clsx`/`tailwind-merge`. No analytics SDK, no auth SDK. |

---

## 17. Analytics integration

### 17.1 Two distinct systems — do not conflate
| System | Owner | Source of truth for | Frontend involvement |
|---|---|---|---|
| **Review Service authoritative analytics** (RC‑6) | `review-service` (outbox events → operational tables) | funnel, conversions, ratings, per‑campaign/service counts | **read‑only** via `GET /review/analytics/*` in the console. The frontend **emits nothing** into this. |
| **Product analytics** (analytics-service) | `analytics-service` (`POST /analytics/events`) | UI usage / drop‑off / friction, for the Sendlo team | the console can emit FE‑safe events via the existing `trackEvent`; the collector emits a **minimal, PII‑free** set |

### 17.2 Console (`Sendlo`) — reuse `trackEvent(name, props)`
Fire on: `review_business_created`, `review_campaign_created`, `review_qr_downloaded { format }`, `review_questionnaire_generated`, `review_questionnaire_published`, `review_context_saved`, `review_analytics_viewed { tab }`. Never include business names or ids beyond an opaque id already used elsewhere in the app; follow existing `ClientEventName` naming (snake_case, `review_` prefix). Add names to `src/types/analytics.ts`.

### 17.3 Collector — minimal, PII‑free, optional
- Only if a lightweight first‑party endpoint is available. **Do not** add a new review-service event (the backend already emits the authoritative funnel).
- If the collector emits at all, it posts to `analytics-service` `POST /analytics/events` with `platform: "web"` and events like: `collector_landing_viewed`, `collector_rating_selected { bucket: "google"|"private" }`, `collector_questionnaire_completed`, `collector_words_submitted { length_bucket }`, `collector_review_generated`, `collector_review_regenerated`, `collector_review_edited`, `collector_review_copied`, `collector_google_opened`, `collector_private_feedback_submitted { length_bucket }`, `collector_completed`, `collector_error { kind }`.
- **Forbidden properties:** any text, `session_token`, `public_token`, exact ratings mapped to a person, campaign/business names.
- `length_bucket` = `"<50" | "50-200" | "200-500" | ">500"`.
- Respect Do‑Not‑Track / a consent flag if the org has one; default to on for anonymous aggregate counts only.

### 17.4 Naming conventions
snake_case verbs in past tense; domain prefix (`review_` console, `collector_` customer); properties are enums/numbers/buckets only.

---

## 18. Accessibility (WCAG 2.2 AA target)

### 18.1 Keyboard & focus
- Every interactive element reachable and operable by keyboard; visible focus ring (Tailwind `--ring`).
- Route change (collector step, console tab): move focus to the new `<h1>`/`<h2>` (`tabIndex={-1}` + `.focus()`), announce via a polite live region ("Step 2 of 3: Your details").
- Modals/dialogs (console/admin): focus trap, `Esc` closes, focus returns to the trigger, `aria-modal="true"`, labelled by the title.
- Sticky action bars must not obscure focused fields — scroll‑padding / `scroll-margin-bottom`.

### 18.2 Forms & errors
- Every input has a programmatic `<label>` (or `aria-label`). Group controls: star rating = `role="radiogroup" aria-labelledby`; each option a real `<input type="radio">` or `role="radio"` with `aria-checked`.
- Errors: `aria-invalid="true"` on the field, message linked via `aria-describedby`, and summarized in an `role="alert"` region at submit; focus moves to the first invalid field.
- Character counters: `aria-live="polite"`, throttled to ~every 20 chars or on pause (not every keystroke).
- Required questions: mark visually and with `aria-required`; the "N required remaining" summary is a polite live region.

### 18.3 Async / dynamic
- Generation: the "Writing your review…" container is `role="status"` (polite). When it resolves, announce "Your review is ready" and move focus to the review textarea.
- Copy success: a visually‑hidden `role="status"` says "Review copied to clipboard".
- Google handoff: the button/link text is explicit ("Open Google Reviews", not "Continue"); if it opens a new tab, say so ("opens Google in a new tab"). `rel="noopener noreferrer"`.
- Questionnaire changes (services change the question set): announce "Questions updated" politely; don't steal focus mid‑typing.
- Loading skeletons: `aria-hidden`; pair with a single polite "Loading…" the first time.

### 18.4 Visual
- Contrast ≥ 4.5:1 text / 3:1 large text & UI components — verify the token set in both themes (the `#0092FE` primary on white passes; check `muted-foreground` on `card`).
- Don't encode meaning in color alone (rating value, funnel stages, active/inactive campaign → also text/icon).
- Target size ≥ 24×24 CSS px (AA) — collector uses ≥ 44 px.
- `prefers-reduced-motion`: disable the generation animation (swap for a static "Working…"), disable `framer-motion` transitions, no auto‑scrolling.
- Respect `prefers-color-scheme` on the collector (or force light for print‑like simplicity — decide in FRONTEND‑2; default: follow system).
- Text resize to 200% without loss of content/function; no fixed heights on text containers.

### 18.5 Concrete checklist per screen
- C‑01: radiogroup rating, labelled; route decision announced.
- C‑03: fieldset/legend per service group; `aria-describedby` for max‑length; error summary.
- C‑05: `role="status"` generation; focus to result; regenerate disabled state has `aria-disabled` + reason.
- C‑06: copy live region; explicit link text; new‑tab warning.
- O‑10 charts: each chart has a text alternative (a data table toggle or `aria-label` summary "Funnel: 100 started → 60 completed → 45 collected").
- A‑01: the reorderable list is keyboard‑operable (up/down buttons, not drag‑only); each row's provider/model labelled.

---

## 19. Responsive / mobile strategy

### 19.1 Collector (mobile‑first, QR primary)
- Design at 360–414 px width first; scale up to a max content width ~560 px (centered) on tablet/desktop.
- One column always. Primary action in a **sticky bottom bar** (`position: sticky; bottom: 0`) with safe‑area insets (`env(safe-area-inset-bottom)`).
- Touch targets ≥ 44 px; spacing ≥ 8 px between them.
- Inputs: `font-size: 16px` minimum (prevents iOS zoom); `inputmode`/`enterkeyhint` set appropriately; `autocomplete="off"` for the free‑text fields.
- Keyboard handling: when the on‑screen keyboard opens, the sticky action bar should sit above it (use `interactionWidget`/`visualViewport` resize or just let it scroll with content on small screens); ensure the submit button is reachable.
- Text wrapping: `overflow-wrap: anywhere` on generated review / feedback previews; horizontal scroll never on `body` — wide content (none expected) in its own `overflow-x:auto`.
- Progress indicator compact (dots or "2/3"), not a wide stepper.
- Network interruption: `OfflineBanner` is non‑blocking, pinned top, auto‑dismiss on reconnect; in‑flight mutations retry with backoff; the user can keep reading.
- No account, no cookies required — works in private browsing (sessionStorage is available there).

### 19.2 Console
- Existing responsive shell: `Sidebar` → `MobileNavDrawer` under `md`. The `/reviews` `ChannelWorkspaceLayout` workspace nav collapses to a top `Select`/drawer on mobile.
- Tables (campaigns, analytics) → card list under `md`; horizontal scroll container as fallback.
- Forms single‑column under `md`.
- Charts: responsive containers (`recharts` `<ResponsiveContainer>`); on mobile show one metric at a time.

### 19.3 Admin
- `AppShell` is desktop‑oriented (acceptable for a control plane). Ensure the AI‑provider editor and tables are usable at ≥ 768 px; below that, allow horizontal scroll and stack the editor rows.

---

## 20. Performance

| Concern | Approach |
|---|---|
| Bundle splitting (collector) | Each `r/[token]/*` step is its own route chunk. Keep shared bundle < ~90 KB gzip. No chart lib, no date lib (use `Intl`), no analytics SDK. |
| Bundle splitting (console) | `/reviews/**` behind route‑level dynamic import; `recharts` only loaded on `/reviews/analytics`. |
| First paint (collector) | SSR/streaming the landing shell; fetch `GET /r/{token}` on the server where possible (it's public, same‑origin) so C‑01 renders with data. Preconnect not needed (same origin). |
| Image handling | **(Re-baseline: the collector landing payload now carries `logo_url`/`welcome_image_url`, public URLs — render them.)** QR (console) fetched as blob on demand, cached in Query; `next/image` not applicable (auth’d blob). Collector has no images beyond an optional business logo (not in the payload today). |
| API request minimization | Collector: 1 GET + 1 POST per step; don't poll `handoff` unless on C‑06; stop `review` polling once `status` is terminal. Console: rely on Query cache + targeted invalidation. |
| Questionnaire rendering | Virtualization not needed (questionnaires are ≤ ~12 questions, `REVIEW_QUESTIONNAIRE_AI_MAX_QUESTIONS`). Plain list. |
| Analytics tables/charts | Server already bounds ranges (≤ 366 d) and returns aggregates; render as‑is. Debounce filter changes (300 ms). Memoize chart data transforms. |
| AI generation UX | Never block the whole app; the "working" state is a contained region. **Prevent duplicate AI requests:** disable trigger while in flight; the server Redis lock + 409 is the backstop; a second tab hitting the same session gets 409 → poll. |
| Mobile perf | Avoid layout thrash from the counter (`aria-live` throttled, `content-visibility` where safe); no heavy shadows/filters; `will-change` only on the generation animation and remove it after. |
| Loading skeletons | Match final layout to avoid CLS; reserve space for the review textarea and action bar. |
| Caching headers | Collector: `no-store` for HTML that embeds session‑derived state; static chunks immutable. |
| No unnecessary infra | No service worker, no PWA, no edge middleware for the collector beyond host routing if the fallback approach is used. |

---

## 21. Testing

Neither repo has a test harness — introduce one in FRONTEND‑1.

### 21.1 Tooling to add
| Repo | Unit/Component | Integration | E2E | a11y |
|---|---|---|---|---|
| collector | **Vitest** + **@testing-library/react** + `jsdom` | MSW (mock the public API) | **Playwright** | `@axe-core/playwright` + `jest-axe` in component tests |
| `Sendlo` | Vitest + RTL (Next 15 compatible config) | MSW | Playwright | axe |
| `sendlo-admin` | Vitest + RTL | MSW | Playwright | axe |

### 21.2 Unit / component
- **State machine** (`lib/stateMachine.ts`): every `SessionState` → canonical step; guard/redirect decisions; branch inference.
- **Validation**: answer‑kind rules (SINGLE/MULTI/TEXT), char limits (4000/5000/1500), zod schemas for console forms.
- **Components**: `StarRating` (keyboard, aria), `QuestionField` variants, `CharCounter` (throttled live region), `ReviewEditor` (edit → PUT), `CopyButton` (clipboard + fallback + live region), `GoogleHandoffButton` (409 → copy‑only), `AnalyticsFilters` (range > 366 d blocked), AI‑provider editor (order = priority, dirty state, no api_key field).
- **Error normalization**: every taxonomy row.
- **Utility fns**: `session.ts`, `normalizeError`, `length_bucket`.

### 21.3 Integration (MSW)
- API client: envelope unwrap, `ApiError` shape, `X-Request-ID` capture, 401 single retry (console), refresh single‑flight (both authed apps).
- Collector session flow against a mock server implementing the state machine (happy path both branches).
- Console: business→location→campaign create chain; service toggle; draft generate→publish; analytics fetch with filters.
- Admin: AI‑provider GET→edit→PUT (atomic array), 422 api_key rejection surfacing.

### 21.4 E2E (Playwright)
**Customer** (`E2E-C*`): valid token → rating → (GOOGLE) services → questionnaire → words → generate → edit → copy → redirect → done; (PRIVATE) rating → feedback → done. Refresh mid‑flow resumes correct step. Regenerate up to the cap.
**Owner** (`E2E-O*`): login → create business → location → campaign → download QR (PNG+SVG) → copy link; toggle a service; generate + publish a questionnaire draft; view analytics with a period filter.
**Admin** (`E2E-A*`, gated on GAP‑1): login → open AI providers → reorder → toggle → save → reload persists; api_key field absent; 422 surfaced. Until GAP‑1: assert the "pending backend" placeholder renders behind the flag.
**Error cases** (`E2E-ERR-*`): invalid token (404→C‑11), expired session (410→C‑10 + start over), campaign deactivated (410→C‑09), duplicate rating (409→resume), duplicate words/feedback (idempotent), 401 (console→login), 403 (admin→placeholder / owner→not‑found), 409 generation lock (poll→ready), 410, 422 (field errors), 429 (C‑12 + disabled action), 502 (C‑05 retry + "write it myself"), network offline (banner + auto‑retry), generation timeout.
**a11y**: axe on every screen in both themes; keyboard‑only run of the full customer flow; focus‑management assertions on step changes; reduced‑motion path.
**Responsive**: customer flow at 360 / 414 / 768 / 1280; console `/reviews` at 375 / 1024 / 1440; sticky action bar not covering inputs with a simulated keyboard.

### 21.5 CI
- Add a GitHub Actions job per repo: install → typecheck → lint → unit → build → Playwright (headless) → axe. Block merge on failure. (Neither repo has CI for the frontend today.)

---

## 22. Deployment / domain architecture

### 22.1 Current topology (verified — audit §1.4)
- **`sendlo.one`** vhost serves **only** `/api/v1/r` → review-service (public) + `/nginx-health`. **No `location /`** — nothing serves a customer frontend there yet. PH‑1‑B raised `proxy_read_timeout` here for the generation chain.
- **Default vhost** serves all business/console/admin APIs incl. `/api/v1/review` and `/api/v1/admin`. **No `location /`** — no frontend served.
- **Gateway origin:** `https://api.sendlo.app`.
- **HTTPS 443:** commented template; must be brought up with a real cert and kept in sync.
- Frontends are deployed **outside** this Nginx (Vercel/static host, judging by `.env` pointing at `api.sendlo.app`).

### 22.2 Recommended production topology

| App | Domain (recommended) | Serves | API origin it calls | CORS |
|---|---|---|---|---|
| Customer collector | **`sendlo.one`** (root) | the collector app | **same origin** `https://sendlo.one/api/v1/r/*` (already proxied by the `sendlo.one` vhost) | **none needed** (same origin) |
| Business console (`Sendlo`) | **`app.sendlo.app`** | the Next.js console | `https://api.sendlo.app/api/v1` (add `/review/*`) | api.sendlo.app must allow `app.sendlo.app` origin (already does for other domains) |
| Super Admin (`sendlo-admin`) | **`admin.sendlo.app`** | the Vite SPA | `https://api.sendlo.app/api/v1/admin` (add `/admin/review/*` — GAP‑1) | already allowed |
| Marketing (`sendlo-website`) | `www.sendlo.app` / `sendlo.app` apex | static site | n/a | n/a |

**To put the collector on `sendlo.one`**, choose one:
1. **(Recommended) Add `location / { proxy_pass http://collector_app; }` to the `sendlo.one` server block** in `infra/nginx/conf.d/sendlo.conf`, with a new `upstream collector_app` (a container running `next start`). `/api/v1/r` stays as‑is. The collector calls the API at a **relative** path → same origin, zero CORS. *(This is a backend/infra change — out of scope for this doc; list it as a deployment prerequisite.)*
2. **Point `sendlo.one` DNS at the static/SSR host** (Vercel) and have that host reverse‑proxy `/api/v1/r/*` to `api.sendlo.app`. Adds a proxy hop + needs `api.sendlo.app` to keep the PH‑1‑B timeout for `/r/*/review`. More moving parts.
3. **Serve the collector from a subpath** (e.g. `sendlo.one/` static, `/api/v1/r` proxied) — same as option 1 without the container if the collector is exported static; but the collector benefits from SSR for the landing, so option 1 is preferred.

### 22.3 Environments

| Var | Local | Staging | Production |
|---|---|---|---|
| Collector `NEXT_PUBLIC_REVIEW_PUBLIC_BASE_URL` | `http://localhost:8xxx/api/v1` (direct review-service) | `https://staging.sendlo.one` (or relative) | `""` (relative — same origin) |
| Console `NEXT_PUBLIC_REVIEW_API_URL` | `http://localhost/api/v1` (local gateway) or direct port | `https://api.staging.sendlo.app/api/v1` | `https://api.sendlo.app/api/v1` |
| Admin `VITE_ADMIN_API_BASE_URL` | `http://localhost:8021/api/v1/admin` | `https://api.staging.sendlo.app/api/v1/admin` | `https://api.sendlo.app/api/v1/admin` |
| Admin `VITE_FEATURE_REVIEW_ADMIN` | `false` until GAP‑1 | `false` | `false` (flip when GAP‑1 deploys) |
| Collector local dev | run review-service + Redis + Postgres via `docker-compose`; point the collector at the review-service host port; seed a niche/service/campaign to get a `public_token` | — | — |

### 22.4 TLS / cookies / DNS prerequisites (flag separately)
- `sendlo.one` and `admin.sendlo.app` need DNS + TLS certs (the 443 block is currently a template).
- No cookies are set by any of these apps (bearer‑token APIs) — no `SameSite`/domain config needed.
- `Referrer-Policy` header on the collector responses (§16).
- Collector CSP header (§16).
- If option 2/3 is chosen, `api.sendlo.app` CORS must add the collector origin and keep `Access-Control-Allow-Methods` for `GET, POST, PUT` and `Content-Type` header — **GAP‑8**.

---

## 23. Backend API gaps (summary — full detail in audit §4)

| ID | Blocks | One‑liner | Priority |
|---|---|---|---|
| GAP‑1 | Super Admin panel (all) | admin-service has no `review` client / `/api/v1/admin/review/*` proxy routes | **P0** for FRONTEND‑5 |
| GAP‑2 | Super Admin routing/nav | no `review_*` RBAC permission codes / role seeds | **P0** for FRONTEND‑5 |
| GAP‑3 | O‑11 owner reviews/feedback inbox | no endpoint to list generated‑review / private‑feedback **content** | P1 |
| GAP‑4 | O‑07 "live version" preview | no non‑draft, session‑free published‑questionnaire read | P1 |
| GAP‑5 | O‑02/O‑06 niche picker | no niche catalog list for the console | P1 |
| GAP‑6 | collector restore | no single `GET /r/{token}/session` (PRIVATE branch has no GET post‑rating) | P2 |
| GAP‑7 | O‑05 "campaign kit" | no kit endpoint / `settings` schema | P3 / deferred |
| GAP‑8 | cross‑origin API calls | CORS allowlist if collector/console aren't same‑origin with the API | P1 (deployment) |

**The frontend must not implement, stub against a fake server, or silently assume any of these.** Blocked screens ship behind a flag or as a labelled placeholder.

---

## 24. Phase plan

Each phase: **objective · scope · screens · routes · endpoints · data models · components · states · tests · dependencies · out‑of‑scope · acceptance · files likely affected.** Ready‑to‑paste implementation prompts are in `docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md`.

### FRONTEND‑0 — Audit + architecture lock
- **Objective:** produce & get sign‑off on this doc set. **No code.**
- **Acceptance:** the three `docs/*.md` files exist, are internally consistent, every endpoint verified against code, every gap labelled, git shows only doc additions.
- **Out of scope:** everything else.

### FRONTEND‑1 — Foundations
- **Objective:** stand up the collector app skeleton, the `/reviews` console workspace skeleton, the shared review API/type layers, missing UI primitives, and the test + a11y + CI toolchain — **no user‑facing feature screens**.
- **Scope:**
  - New repo/app `products/sendlo-collector`: Next.js 15 App Router scaffold, Tailwind token copy, `collectorClient`, `session.ts`, `stateMachine.ts` (with tests), `CollectorLayout`, `error.tsx` mapping, `not-found.tsx`, env wiring, CSP + Referrer‑Policy headers, Playwright + Vitest + axe + CI.
  - `Sendlo`: add `NEXT_PUBLIC_REVIEW_API_URL` to `config/env.ts`; `src/api/review.ts` + `src/types/review.ts` (all contract types); extend `qk` with `review*`; add missing `components/ui/*` (`dialog`, `alert-dialog`, `tabs`, `select`, `textarea`, `radio-group`, `progress`, `skeleton`, `table`); `(protected)/reviews/layout.tsx` (workspace nav + error boundary) + a placeholder `/reviews` page; un‑comment the `Reviews` nav item; add a `blob` branch to `interceptor.ts`; Vitest + RTL + MSW + Playwright + axe + CI.
  - `sendlo-admin`: `src/api/review.ts` (GAP‑1 contract types only, no live calls), `src/types/review.ts`, `VITE_FEATURE_REVIEW_ADMIN` flag, nav + router placeholders behind the flag, test toolchain + CI.
- **Endpoints:** none called yet (types only).
- **States:** N/A (skeletons).
- **Tests:** state‑machine unit tests; `collectorClient` envelope/error tests; CI green on all three.
- **Dependencies:** FRONTEND‑0 approved.
- **Out of scope:** any real screen, any real API call, any Super Admin live integration.
- **Acceptance:** all three apps build, lint, typecheck, and run their (mostly empty) test + a11y suites in CI; `/reviews` renders a placeholder inside the workspace; collector `/r/anything` renders a "not found" without crashing; no dependency added to `Sendlo`/`sendlo-admin` beyond dev‑test tooling and the shadcn primitives.
- **Files likely affected:** new `sendlo-collector/**`; `Sendlo/src/{config/env.ts, api/review.ts, types/review.ts, lib/queryKeys.ts, services/interceptor.ts, components/ui/*, components/layout/nav-items.ts, app/(protected)/reviews/**}`, `Sendlo/package.json` (dev deps + primitives only); `sendlo-admin/src/{api/review.ts, types/review.ts, lib/nav.ts, router.tsx}`, `sendlo-admin/.env.example`.

### FRONTEND‑2 — Customer Review Collector
- **Objective:** the full anonymous customer flow, both branches, resilient to refresh/expiry/rate‑limit/offline/generation‑failure.
- **Screens:** C‑01…C‑13. **Routes:** §6.1. **Endpoints:** P1–P17.
- **Data models:** `LandingResponse`, `StartSessionResponse`, `RatingResponse`, `QuestionnaireResponse`, `GeneratedReviewResponse`, handoff shapes (audit §3.1).
- **Components:** `StarRating`, `StepProgress`, `QuestionField`, `CharCounter`, `ReviewEditor`, `CopyButton`, `GoogleHandoffButton`, `StickyActionBar`, `FullScreenMessage`, `OfflineBanner`.
- **States:** every row of §15 that can occur in the collector; generation `working/ready/failed/lock‑busy/cap`.
- **Tests:** E2E‑C1…C10, E2E‑ERR‑*, a11y (both themes, keyboard‑only full run), responsive (360/414/768/1280), reduced‑motion.
- **Dependencies:** FRONTEND‑1.
- **Out of scope:** owner/admin; any Google auto‑submit; product‑analytics beyond the FE‑safe set; GAP‑6 (implement the probing workaround).
- **Acceptance:** both branches complete against a real local review-service; refresh at any step resumes correctly; 410/404/429/502/offline each show the specified screen; no PII in any outbound analytics/log; axe passes on every screen; Lighthouse mobile perf ≥ 90 on C‑01; copy wording audited for "not posted to Google".
- **Files likely affected:** `sendlo-collector/app/r/[token]/**`, `sendlo-collector/components/**`, `sendlo-collector/lib/**`, tests.

### FRONTEND‑3 — Business Owner panel (core)
- **Objective:** businesses, locations, campaigns + QR, service adopt‑list, business context.
- **Screens:** O‑01…O‑06, O‑09, O‑12. **Routes:** §6.2. **Endpoints:** `/review/businesses`, `/review/locations`, `/review/campaigns` (+activate/deactivate + qr), `/review/businesses/{id}/services`, `/review/businesses/{id}/context` (+activate). Niche list = **GAP‑5** (render a text `niche` field + a "niche id" advanced input with a warning until GAP‑5; do not fake a list).
- **Components:** `BusinessForm`, `LocationForm`, `CampaignForm`, `QrPanel`, `ServiceToggleList`, `ContextForm`, workspace nav.
- **States:** list/empty/loading/form/validation(422)/404‑not‑in‑account/delete‑confirm/deactivate‑warning/unsaved‑guard.
- **Tests:** E2E‑O1…O5, O7; unit for forms (zod), QR blob fetch, optimistic toggle rollback.
- **Dependencies:** FRONTEND‑1. (GAP‑5 partially blocks O‑06 usefulness — ship with the advanced input + a "coming soon" note.)
- **Out of scope:** questionnaire drafts, analytics, inbox (O‑07/O‑08/O‑10/O‑11).
- **Acceptance:** a creator can go from zero to a working QR that a phone can scan into the FRONTEND‑2 flow; ownership boundary verified (another account's ids → not‑found); deactivating a campaign is clearly explained; axe + responsive pass; no new state library.
- **Files likely affected:** `Sendlo/src/{api/review.ts, hooks/review/*, components/reviews/*, app/(protected)/reviews/**}`.

### FRONTEND‑4 — Business Owner panel (questionnaires + analytics)
- **Objective:** per‑business AI questionnaire drafts (generate/preview/publish/discard/history) and RC‑6 analytics.
- **Screens:** O‑07, O‑08, O‑10. **Endpoints:** `questionnaire-drafts` (+publish/discard), `GET /review/analytics/*`. Published‑preview tab = **GAP‑4** (disabled with a note).
- **Components:** `QuestionnaireDraftList`, `QuestionnairePreview`, `AnalyticsFilters`, `FunnelChart`, `RatingDistribution`, `TimeseriesChart` (recharts, lazy).
- **States:** generating (seconds)/draft/published/history; analytics data/empty/range‑cap(422); metric select.
- **Tests:** E2E‑O6, O8; unit for range‑cap guard, metric allow‑list handling, chart data transforms, publish confirm.
- **Dependencies:** FRONTEND‑1 (+ FRONTEND‑3 for the business/service context).
- **Out of scope:** manual question editing (unsupported); owner inbox (GAP‑3).
- **Acceptance:** generate→publish updates what the FRONTEND‑2 questionnaire serves for **new** sessions; in‑progress sessions unaffected (documented + optionally demonstrated); analytics renders all six views with scoping + period; charts have text alternatives; > 366‑day range is blocked with the API's message.
- **Files likely affected:** `Sendlo/src/{api/review.ts, hooks/review/*, components/reviews/*, app/(protected)/reviews/**}`, `Sendlo/package.json` (recharts already present).

### FRONTEND‑5 — Super Admin panel — **gated on GAP‑1 + GAP‑2**
- **Objective:** AI provider chain, global catalog + questionnaires, super‑admin context override.
- **Screens:** A‑01…A‑05. **Endpoints:** `/api/v1/admin/review/*` (GAP‑1 contract). **Permissions:** GAP‑2 codes.
- **Components:** `AiProviderChainEditor` (order = priority, dirty state, confirm `PUT`, no api_key), `CatalogEditor`, `GlobalQuestionnaireDrafts`, `SuperAdminContextForm`, business lookup.
- **States:** list/edit/dirty/confirm/saved/422‑field‑map/403‑no‑permission/health badge.
- **Tests:** E2E‑A1…A3 (when GAP‑1 present) or placeholder assertions (when not); unit for the priority‑from‑order transform and the api_key‑absent guarantee.
- **Dependencies:** **GAP‑1 + GAP‑2 deployed.** Without them: deliver every screen behind `VITE_FEATURE_REVIEW_ADMIN=false` as a `PlaceholderPage` and stop.
- **Out of scope:** model discovery, provider test button, cost dashboards, per‑business AI settings, manual question editing (all unsupported — §9.5).
- **Acceptance:** with GAP‑1 live: a permitted admin can view + reorder + toggle + save the provider chain and the change persists atomically; api_key field is provably absent; RBAC hides nav for unpermitted admins and admin-service rejects them; audit entries written. Without GAP‑1: placeholders render, no live calls, flag documented.
- **Files likely affected:** `sendlo-admin/src/{api/review.ts, features/review/*, pages/review/*, lib/nav.ts, router.tsx}`.

### FRONTEND‑6 — Polish / a11y / responsive / performance / QA / release audit
- **Objective:** harden everything; full E2E matrix; production readiness.
- **Scope:** cross‑browser (Chromium/WebKit/Firefox) + real‑device pass for the collector; axe on 100% of screens in both themes; reduced‑motion; keyboard‑only; Lighthouse budgets (collector C‑01 mobile perf ≥ 90, a11y = 100); bundle‑size budgets enforced in CI; error‑taxonomy coverage E2E; analytics‑privacy audit (no PII leaves the collector); copy audit ("not posted to Google"); print stylesheet for QR; empty/loading/error states screenshot review; staging smoke; release checklist.
- **Tests:** the complete matrix in §21.4 green in CI; visual regression optional.
- **Dependencies:** FRONTEND‑2/3/4 (and 5 if unblocked).
- **Acceptance:** the §25 acceptance criteria all pass; a release audit doc is produced; sign‑off.

**Sequencing:** `0 → 1 → 2` and `1 → 3 → 4` (3/4 can overlap 2 after 1). `5` after GAP‑1/2. `6` last. Nothing in 2/3/4 depends on 5.

---

## 25. Acceptance criteria (program‑level)

**Customer**
- [ ] Valid token → full GOOGLE flow → review generated, editable, copied, Google link opened — end to end against a real review-service.
- [ ] Valid token → 1–3★ → private feedback submitted → thank‑you. No "public"/"Google" language on this branch.
- [ ] Browser refresh at every step resumes at the correct step; back/forward never violate the state machine.
- [ ] 404 → C‑11; 410 inactive → C‑09; 410 expired → C‑10 + "start over"; 429 → C‑12 + disabled action; 502 → C‑05 retry + "write it myself"; offline → banner + auto‑retry.
- [ ] Regenerate respects `regenerations_remaining`; generation lock (409) → poll → ready.
- [ ] `session_token` never in `localStorage`, URL, logs, or analytics; no customer text in analytics/logs.
- [ ] axe passes on every screen in light + dark; full flow completable with keyboard only; reduced‑motion honored.
- [ ] Lighthouse (mobile) on C‑01: Perf ≥ 90, A11y = 100, Best Practices ≥ 95.
- [ ] Copy audit: no "posted to Google" / "submitted" / "published" wording anywhere.

**Business Owner**
- [ ] Zero → business → location → campaign → downloadable QR (PNG+SVG) + copyable public link that scans into the customer flow.
- [ ] Ownership boundary: another account's business/location/campaign id → "not found in your account", never data leak.
- [ ] Service adopt‑list toggles reflected in the customer questionnaire.
- [ ] Questionnaire: generate → preview → publish (confirmed) → new customer sessions get the new version; discard works; history visible.
- [ ] Business context: save creates a new active version; prior versions re‑activatable; super‑admin layer shown read‑only.
- [ ] Analytics: all six views render with business + campaign/location scope + period; > 366‑day range blocked with the API message; charts have text alternatives; no customer PII rendered.
- [ ] No new state‑management library; reuses `apiRequest`/`qk`/`hooks` patterns.

**Super Admin** (with GAP‑1/2)
- [ ] Permitted admin: view + reorder + enable/disable + save the provider chain; persists atomically; `priority 0` = default.
- [ ] `api_key` field provably absent; a 422 maps to the offending row.
- [ ] Unpermitted admin: nav hidden and API rejects (403) — verified independently of the UI.
- [ ] Audit entries written on every mutating proxied call.
- Without GAP‑1/2: [ ] screens render as labelled placeholders behind the flag; no live calls.

**Cross‑cutting**
- [ ] All three apps: typecheck + lint + unit + build + Playwright + axe green in CI; merges blocked on failure.
- [ ] Error taxonomy (§15) has E2E coverage for every row that can occur per surface.
- [ ] No `NEXT_PUBLIC_`/`VITE_` secret; no provider key / admin credential / DB cred reachable from any bundle.
- [ ] Bundle budgets: collector shared JS < 90 KB gz; `/reviews` route chunk lazy; `recharts` only on analytics.

---

## 26. Risks

| Risk | Impact | Likelihood | Mitigation |
|---|---|---|---|
| `sendlo.one` has no frontend deploy target | collector can't ship | High (today) | Deployment prerequisite (§22.2 option 1); raise before FRONTEND‑2 finishes |
| GAP‑1/GAP‑2 not scheduled | Super Admin panel blocked | Med | FRONTEND‑5 ships placeholders behind a flag; escalate the backend phase early |
| GAP‑3 (owner can't read reviews) surprises stakeholders | perceived "half a product" | Med | Set expectations now: RC‑6 is intentionally content‑free; O‑11 is a flagged stub with a clear "coming soon" |
| AI generation latency (up to ~45 s chain) on flaky mobile networks | customer abandons at C‑05 | Med | Reassuring `role="status"` copy, "write it myself" escape hatch, 409‑poll, no fake progress bar; PH‑1‑B timeout already tuned server‑side |
| No test/a11y harness in either repo | quality regressions, slow reviews | High | FRONTEND‑1 introduces Vitest+RTL+MSW+Playwright+axe+CI before any feature code |
| `Sendlo` is "not the Next.js you know" (per `AGENTS.md`) | wasted time on wrong APIs | Med | Read `node_modules/next/dist/docs/` first (enforced in the phase prompts) |
| shadcn `base-nova` primitive drift between the two apps | inconsistent UI | Low | Pin the same primitive versions; document the add list in FRONTEND‑1 |
| Collector CORS if not same‑origin | broken prod | Med | Mandate same‑origin `sendlo.one` (§22.2 opt 1); GAP‑8 if not |
| Clipboard API blocked (non‑HTTPS / no gesture) | copy fails silently | Low | HTTPS enforced; copy only on button click; `execCommand` fallback; visible failure state |
| Rate limits hit during E2E / demos | flaky tests, bad demos | Med | Per‑test IPs / reset Redis in CI; back‑off + disabled‑action UX; document limits |
| Retention redaction (`[redacted]`) in a future O‑11 | confusing owner UI | Low (blocked) | When GAP‑3 lands, spec `[redacted]` rendering + retention explainer |
| Questionnaire `TIMESERIES_METRICS` list not exposed | brittle hardcoded list | Low | Fetch once and read the 422 message, or keep a doc‑synced constant with a test |

---

## 27. Deferred items

- **O‑11 Owner reviews/feedback inbox** — deferred until **GAP‑3** (needs a product decision on PII exposure + retention wording).
- **Owner published‑questionnaire live preview** — deferred until **GAP‑4**.
- **Niche picker UX** — minimal until **GAP‑5**; ship a text field + advanced id input with a warning.
- **Universal `GET /r/{token}/session`** — deferred (**GAP‑6**); collector uses branch probing.
- **Campaign "kit" / poster generator / `settings` schema UI** — deferred (**GAP‑7**).
- **Collector product analytics** — optional; ship the flow without it if no PII‑safe endpoint is ready.
- **PWA / offline queue for the collector** — not planned; the flow is short and server‑authoritative.
- **i18n / multi‑language collector** — not in scope (backend `language` is a generation hint, not a UI locale); design strings for later extraction.
- **Admin: provider connectivity test, model discovery, cost dashboards, per‑business AI settings** — no backend support; explicitly out (§9.5).
- **Mobile app (Expo) Review Collector surface** — not in scope.
- **Real‑time updates** (websockets/SSE) for owner analytics — not needed; RC‑6 is polled.

---

## 28. Traceability matrix

The full capability → endpoint → route → screen → role → state → test → acceptance matrix is in **`docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md` §6**. It is the single source of truth; this plan's phases (§24) and acceptance criteria (§25) reference the same IDs (`P1`–`P17`, `C‑01`–`C‑13`, `O‑01`–`O‑12`, `A‑01`–`A‑05`, `GAP‑1`–`GAP‑8`, `E2E‑*`).

---

**FRONTEND AUDIT + IMPLEMENTATION SPECIFICATION COMPLETE — IMPLEMENTATION NOT STARTED.**
