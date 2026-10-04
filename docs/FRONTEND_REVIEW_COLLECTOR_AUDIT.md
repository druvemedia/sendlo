# Frontend Review Collector — Full Audit

**Status:** FRONTEND AUDIT + IMPLEMENTATION SPECIFICATION — DOCUMENTATION ONLY
**Baseline backend:** `main` @ `8af4a0a` (RC-1…RC-9, RC-2-AI, AI-1, PH-1, PH-1-FIX-A locked) — **re-baselined 2026-10-03 @ `9ce9b53`, see the Re-baseline box below**
**Companion documents:**
- `docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md` — the main spec (28-section structure)
- `docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md` — ready-to-paste phase prompts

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
> - **Mobile scope:** the creator mobile app has no Review Collector surface planned (§1.1 below). If that
>   changes, every owner route works from mobile; the customer `/r/*` flow stays web-only.

> This document is an **architecture / audit** deliverable. No frontend or backend
> source, schema, API, or dependency was modified in producing it. All API
> contracts below were read directly from `review-service/app/api/**`,
> `review-service/app/schemas/**`, `shared-lib/sendlo_shared/**`, and
> `infra/nginx/conf.d/sendlo.conf`. Nothing here is invented; every gap is
> explicitly labelled **BACKEND GAP** and left unimplemented.

---

## 1. Repository discovery

### 1.1 Repositories in `products/`

| Repo | Purpose (as built) | Framework | Relevance to Review Collector |
|---|---|---|---|
| `Sendlo/` | Business‑owner **console** (creator dashboard) | **Next.js 15.5.20 / React 19 / App Router / TypeScript** | **Business Owner panel** target |
| `sendlo-admin/` | **Super Admin** control plane | **Vite 8 / React 19 / react-router-dom 7 / TypeScript** | **Super Admin panel** target |
| `Sendlo-App/mobile-app/` | Creator mobile app | Expo / React Native 0.86 | Out of scope (native; no Review Collector surface planned) |
| `sendlo-website/` | Marketing site | Static HTML/CSS/JS | Out of scope (no app surfaces) |
| *(none)* | **Customer review collector** (`/r/{token}`) | — | **Does not exist — greenfield** |

### 1.2 `Sendlo/` (business-owner console) — verified facts

| Aspect | Value (source) |
|---|---|
| Framework | Next.js `15.5.20`, App Router, React `19`, TypeScript `5` (`package.json`) |
| Package manager | **npm** (`package-lock.json`, 384 KB) |
| Build | `next build`; `next.config.ts` only sets `outputFileTracingRoot` |
| Routing | App Router; route groups `src/app/(auth)/` and `src/app/(protected)/`. **No `middleware.ts`.** |
| Data fetching | **TanStack Query v5** (`@tanstack/react-query`, `react-query-devtools`) |
| API client | Custom **`fetch`** wrapper `apiRequest(baseUrl, path, opts)` in `src/services/interceptor.ts`. `axios` + `axios-retry` are in `package.json` but **not used by the app code** (legacy dep). |
| API base URLs | Per‑service env vars in `src/config/env.ts` via `required()` (throws if missing): `NEXT_PUBLIC_AUTH_API_URL`, `…_INSTAGRAM_…`, `…_AUTOMATION_…`, `…_PAYMENT_…`, `…_ANALYTICS_…`, `…_USAGE_…`, `…_NOTIFICATION_…`. Prod (`.env.local`): all → `https://api.sendlo.app/api/v1`. |
| Auth | Bearer JWT (auth-service). **Access token in memory** (`zustand` store `src/store/authStore.ts`). **Refresh token** in `localStorage` (remember me) or `sessionStorage` (`src/lib/tokenStorage.ts`). Silent single‑flight refresh `ensureFreshAccessToken()` in `src/services/refresh.ts`. One reactive 401 retry in `interceptor.ts`. Redirect on `status==="unauthenticated"` in `(protected)/layout.tsx`. |
| Error model | `ApiError { status, message, errors[], requestId, code, isCapabilityError, isSessionTerminal, isUsageLimitError }` in `src/services/error.ts`. Envelope type `src/types/envelope.ts`. |
| Envelope | `{ success, message, data, errors[], metadata }` — `interceptor.ts` returns `envelope.data` on success, throws `ApiError` otherwise. |
| State mgmt | TanStack Query for server state; **zustand only** for `authStore` + `registrationStore`. Query keys centralized in `src/lib/queryKeys.ts` (`qk`). |
| Domain layering | `src/api/<domain>.ts` (thin endpoint fns) → `src/hooks/<domain>/useXxx.ts` (React Query hooks) → components. |
| Forms | `react-hook-form` + `zod` + `@hookform/resolvers`; helpers `src/lib/formErrors.ts`, `src/lib/validation.ts`; shared `components/shared/form-field.tsx`, `submit-button.tsx`. |
| Design system | **shadcn/ui**, style `"base-nova"`, `@base-ui/react`, **Tailwind v4** (`@theme inline`, CSS vars in `src/app/globals.css`), `baseColor: neutral`, `--radius: 10px`, `--primary: #0092FE`. Dark mode via `.dark` class + `next-themes`. |
| UI primitives present | `src/components/ui/`: `avatar, badge, button, card, checkbox, input, label, popover, separator, tooltip` (10 only). **Missing and needed:** `dialog/alert-dialog, tabs, select, textarea, radio-group, progress, skeleton, sheet, table, alert, sonner wrapper`. |
| Shared components | `src/components/shared/`: `form-field, error-banner, empty-panel, full-screen-spinner, status-pill, submit-button, capability-error-panel, channel-header, channel-workspace-layout, activity-timeline, process-flow, settings-layout, otp-input, password-*`. |
| Toasts | `sonner` `<Toaster position="top-center" richColors />` in `src/app/layout.tsx`. |
| Icons | `lucide-react`. Charts: `recharts`. Dates: `date-fns`, `react-day-picker`. Command menu: `cmdk`. Animation: `framer-motion`. |
| Layout | `(protected)/layout.tsx` → `Sidebar` + `Topbar` + `MobileNavDrawer`. Nav in `src/components/layout/nav-items.ts`. |
| **Review Collector hooks already present in nav** | `nav-items.ts` contains a **commented** `{ label: "Reviews", href: "/reviews", icon: Star }` under "Communication" and `WORKSPACE_ROUTE_PREFIXES = ["/instagram", "/whatsapp", "/reviews"]` — i.e. the console team already reserved `/reviews` as a **`ChannelWorkspaceLayout` workspace** mirroring `/instagram`. |
| Product analytics | `src/lib/analytics-events.ts` `trackEvent(name, props)` — fire‑and‑forget → `src/api/analytics.ts#trackEvents` → analytics-service `POST /analytics/events` `{ events: [{ event_name, platform: "web", properties }] }`. Event names typed in `src/types/analytics.ts` (`ClientEventName`). |
| Testing | **None wired.** No test runner, no `@testing-library`, no Playwright/Cypress in `package.json`. `docs/frontend-handbook/20-testing-guide.md` exists but no harness. |
| E2E | None. |
| a11y tooling | None (no `eslint-plugin-jsx-a11y`, no axe). |
| Mock layer | `NEXT_PUBLIC_USE_MOCK_API=true` still set for unbacked domains (contacts, dashboard summary). Referenced `src/lib/api-client.ts` is **not present** in `src/lib/` today. |
| Docs convention | `docs/frontend-handbook/01…22-*.md` + `docs/frontend-integration/00…08-*.md`. |
| Agent rule | `AGENTS.md`: "This is NOT the Next.js you know… Read the relevant guide in `node_modules/next/dist/docs/` before writing any code." |
| Existing routes | `/` (splash→redirect), `(auth)`: `/login`, `/register` (+`/verify`, `/set-password`, `/add-identifier`), `/forgot-password`, `/reset-password`. `(protected)`: `/dashboard`, `/analytics`, `/billing`, `/instagram` (+`/auto-replies/new`, `/auto-replies/[id]/edit`), `/settings`. Also `/instagram/callback`. |

### 1.3 `sendlo-admin/` (Super Admin) — verified facts

| Aspect | Value (source) |
|---|---|
| Framework | Vite `8`, React `19`, `react-router-dom` `7`, TypeScript `~6` (`package.json`) |
| Package manager | **npm** (`package-lock.json`). Lint: `oxlint`. Build: `tsc -b && vite build`. |
| Routing | `createBrowserRouter` in `src/router.tsx`. Guards: `ProtectedRoute` (auth) + `PermissionRoute code="x.read"` (RBAC). Layout `src/components/layout/AppShell.tsx`. Pages `src/pages/*Page.tsx`; feature modules `src/features/<x>/`. |
| API client | **axios** `apiClient` in `src/api/client.ts`; base `VITE_ADMIN_API_BASE_URL` (prod `https://api.sendlo.app/api/v1/admin`). Single‑flight refresh; `window` event `sendlo-admin:unauthorized`. Envelope unwrappers `unwrap / unwrapNullable / unwrapVoid / unwrapPage`. `toApiError` → `ApiError { status }` in `src/api/errors.ts`. |
| Auth | `src/auth/AuthContext.tsx` — JWT from admin-service login; token in `sessionStorage` (`src/lib/token.ts`); `jwt-decode` for expiry timer. `/me` returns `{ admin, permissions: string[] }`; `hasPermission(code)`. |
| RBAC | Permission codes drive **both** sidebar (`src/lib/nav.ts`) and routes (`router.tsx`). Existing: `dashboard.read`, `users.read`, `plans.read`, `subscriptions.read`, `payments.read`, `features.read`, `notifications.read`, `automations.read`, `instagram.read`, `admins.manage`, `audit_logs.read`. |
| Design system | shadcn/ui + Tailwind v4 + `@fontsource-variable/geist`. Richer `src/components/ui/`: `alert, avatar, badge, button, card, checkbox, dialog, dropdown-menu, input, label, select, separator, sheet, skeleton, sonner, switch, table, tabs, tooltip`. Shared: `GenericResourceTable`, `Pagination`, `ErrorState`, `PlaceholderPage`, `PlanConfigForm`, `EntitlementOverrideForm`. |
| Data fetching | TanStack Query v5; per‑feature `src/features/<x>/hooks.ts`. |
| Charts | Custom (`src/features/dashboard/TrendChart.tsx`, `TrendSparkline.tsx`, `FlowComparisonChart.tsx`) — no `recharts` dep; SVG/hand-rolled. |
| Testing / E2E / a11y | **None wired.** |
| Docs | `docs/admin-frontend-integration/01…06-*.md`. |
| Existing pages | `/` Dashboard, `/users`, `/plans`, `/subscriptions`, `/payments`, `/features`, `/notifications`, `/automations`, `/instagram-accounts`, `/admins`, `/audit-log`, `/bootstrap` (pre-auth), `/login`, `/forgot-password`, `/reset-password`. |
| **Review capability today** | **None.** No `review*` page, route, api module, nav item, or permission. `apiClient` base is hard‑scoped to `/api/v1/admin`. |

### 1.4 Deployment / domain topology (from `infra/nginx/conf.d/sendlo.conf`)

| vhost | `server_name` | Locations | Notes |
|---|---|---|---|
| Default / gateway | `_` (:80) | `/api/v1/auth`, `/oauth`, `/accounts`, `/instagram`, `/media`, `/automation`, `/message-templates`, `/webhook`, `/plans`, `/checkout`, `/subscription`, `/payments`, `/invoices`, `/billing`, `/analytics`, `/admin`, `/usage`, `/notifications`, `/gmb`, `/whatsapp`, **`/api/v1/review`** → `review_service` (creator JWT), `/avatars/`, `*/health`, `*/docs`. **No `location /`** (no frontend served). **No `/api/v1/internal/*`. No `/api/v1/r/*`.** |
| Customer collector | **`sendlo.one`** (:80) | **`/api/v1/r`** → `review_service` **only**, `/nginx-health`. **No `location /` — no customer frontend is served here yet.** PH‑1‑B raised `proxy_read_timeout` on this block for the AI generation chain. |
| HTTPS 443 | `_` | Commented template; "keep in sync". |

- Public API gateway origin used by both frontends today: **`https://api.sendlo.app`**.
- `review-service` config default `REVIEW_PUBLIC_BASE_URL = https://sendlo.one` (QR encodes `${public_base_url}/r/{public_token}`).
- `/api/v1/internal/*` on review-service has **no Nginx location at all** — internal network only; reachable **only** by a service holding `ADMIN_SERVICE_CREDENTIAL`.

---

## 2. Existing frontend product audit — what exists vs. what is missing

| Surface | Customer collector | Business‑owner console (`Sendlo`) | Super Admin (`sendlo-admin`) |
|---|---|---|---|
| Authentication screens | N/A (anonymous) | ✅ login/register/reset | ✅ login/reset/bootstrap |
| App shell / nav / layout | ❌ none | ✅ Sidebar/Topbar/MobileNavDrawer + `ChannelWorkspaceLayout` | ✅ `AppShell` + permission nav |
| Dashboard | ❌ | ✅ `/dashboard` (non‑review) | ✅ `/` (non‑review) |
| Businesses mgmt | ❌ | ❌ **missing** (backend ready) | ❌ (not a super‑admin concern except context override) |
| Locations mgmt | ❌ | ❌ **missing** (backend ready) | ❌ |
| Campaigns mgmt + QR | ❌ | ❌ **missing** (backend ready) | ❌ |
| Service adopt‑list | ❌ | ❌ **missing** (backend ready) | ❌ |
| Questionnaire (owner AI drafts) | ❌ | ❌ **missing** (backend ready) | ❌ (global catalog drafts — backend ready, proxy gap) |
| Business context editor | ❌ | ❌ **missing** (backend ready) | ❌ (super‑admin layer — proxy gap) |
| Review analytics (RC‑6) | ❌ | ❌ **missing** (backend ready); generic `/analytics` is analytics‑service, unrelated | ❌ |
| Reviews / private‑feedback content views | ❌ | ❌ **missing** + **BACKEND GAP** (no content endpoint) | ❌ |
| AI provider config | ❌ | ❌ (not an owner concern) | ❌ **missing** + **BACKEND GAP** (admin proxy) |
| Global catalog authoring | ❌ | ❌ | ❌ **missing** + **BACKEND GAP** (admin proxy) |
| Customer rating flow | ❌ **entirely missing** | ❌ | ❌ |
| Customer questionnaire flow | ❌ **entirely missing** | ❌ | ❌ |
| Customer review generation / edit / copy / Google handoff | ❌ **entirely missing** | ❌ | ❌ |
| Customer private feedback | ❌ **entirely missing** | ❌ | ❌ |

**Reusable architecture (high value, adopt as‑is):**
- `Sendlo`: `apiRequest` pattern, `ApiError`, envelope types, `qk` query‑key factory, `api/*` + `hooks/*` layering, `ChannelWorkspaceLayout`, `empty-panel`, `error-banner`, `full-screen-spinner`, `form-field`, `submit-button`, `status-pill`, `activity-timeline`, `trackEvent`, Tailwind token set, sonner Toaster.
- `sendlo-admin`: `apiClient` + `unwrap*`, `PermissionRoute`, `RequirePermission`, `GenericResourceTable`, `Pagination`, `ErrorState`, `PlaceholderPage`, `AppShell`, richer `ui/*` set (dialog/tabs/select/table/skeleton/switch), `lib/nav.ts` permission‑driven nav.

**Technical debt / risks to be aware of:**
- Neither frontend has any test/E2E/a11y tooling — Review Collector work must **introduce** it (see Phase plan).
- `Sendlo` `components/ui/*` is a minimal subset; several primitives must be added via `npx shadcn add` before building forms/tabs/dialogs.
- `Sendlo` still carries a mock‑API flag and dangling `api-client.ts` reference in docs — do not reintroduce mocks for Review Collector; all endpoints are real.
- `axios`/`axios-retry` unused in `Sendlo` — do not add a second HTTP path; extend `apiRequest`.
- `sendlo-admin` `apiClient` base is hard‑bound to `/api/v1/admin` — the Super Admin review UI **cannot** talk to `review-service` directly; it depends on new admin-service proxy routes (**BACKEND GAP**).

---

## 3. Backend contract audit — full endpoint inventory

### 3.0 Conventions (verified in `shared-lib`)

- **Envelope (every endpoint):** `{ "success": bool, "message": str, "data": T|null, "errors": [ {code?, field?, message, type?, limit?, current?} ], "metadata": {request_id, page, page_size, total}|null }`.
- **Error rendering** (`shared-lib/sendlo_shared/exceptions/handlers.py`):
  - `AppException` → its `status_code`, `errors: [{code: error_code, message}]` (or the exception's own `errors`).
  - `RequestValidationError` (Pydantic, incl. `extra="forbid"` violations) → **422**, `errors: [{field, message, type}]`, `message: "Validation failed"`.
  - `StarletteHTTPException` → status + `message`.
  - Unhandled → **500** `"An unexpected error occurred"`.
- **`X-Request-ID`** response header mirrors `metadata.request_id` (surface it in error UIs and logs).
- **Error codes seen:** `VALIDATION_ERROR` (422), `UNAUTHORIZED` (401), `FORBIDDEN` (403), `NOT_FOUND` (404), `CONFLICT` (409), `RATE_LIMITED` (429), `EXTERNAL_SERVICE_ERROR` (502), `USAGE_LIMIT_EXCEEDED` (403, `errors[0].message == "limit_exceeded"`), `INTERNAL_ERROR` (500), and review‑local **`CAMPAIGN_INACTIVE` (410)**, **`SESSION_EXPIRED` (410)**.
- **Auth surfaces:** console = creator JWT (`Authorization: Bearer`), issuer/audience per `jwt_*` settings. public = **none**. internal = `ADMIN_SERVICE_CREDENTIAL` header, **no Nginx location**.
- **Idempotency:** the public flow is a **server‑owned state machine**; a client that re‑POSTs to jump a step gets **409**. Terminal steps (`/feedback`, `/words`, `POST /review`) are **replay‑idempotent** and return `already_*: true` with no second event.

### 3.1 PUBLIC customer API — `/api/v1/r/*` (no auth; per‑IP fixed‑window rate limit; `sendlo.one` vhost)

Path param `{public_token}` = opaque campaign token. Every mutating call carries `session_token` **in the body** (`extra="forbid"` — any extra field → 422). `session_token`: 1–64 chars. Session TTL: **24h** (`REVIEW_SESSION_TTL_HOURS`).

| # | Method / Path | Rate scope (default/min) | Request | Success `data` | Key errors | Emits |
|---|---|---|---|---|---|---|
| P1 | `GET /r/{public_token}` | `review-public-landing` (120) | `?device=` (opt) | `{ public_token, campaign_name, business:{name,niche}, location:{name,area_served}, google_route_min_rating: 4 }` | 404 `NOT_FOUND` (unknown token), **410 `CAMPAIGN_INACTIVE`** (campaign/location/business deactivated or parents deleted) | `review.page_viewed` |
| P2 | `POST /r/{public_token}/session` | `review-session-create` (30) | `{ device?, referrer? }` (body optional) | `{ session_token, state: "STARTED" }` | 404, 410 | `review.session_started` |
| P3 | `POST /r/{public_token}/rating` | `review-rating` (60) | `{ session_token, rating: 1..5 }` | `{ state: "RATED", rating, route: "GOOGLE"\|"PRIVATE", google_review_url?: str }` | 404 (session missing / wrong campaign), **410 `SESSION_EXPIRED`**, **409** (`state != STARTED` — "A rating has already been recorded"), 422 (rating range) | `review.rating_selected` |
| P4 | `GET /r/{public_token}/services` | `review-questionnaire` (120) | — (no session needed) | `{ services: [{ id, slug, name, description, position }] }` | 404, 410 | — |
| P5 | `POST /r/{public_token}/services` | `review-questionnaire` | `{ session_token, service_ids: [uuid] (1..50) }` | `QuestionnaireResponse` (see 3.1.1) | 409 (rating not submitted / not GOOGLE route / services already locked), 404 (a service not offered/inactive), 422 (min 1) | `review.service_selected` |
| P6 | `GET /r/{public_token}/questionnaire` | `review-questionnaire` | `?session_token=` | `QuestionnaireResponse` | 409 (no service selected), 404/410 | — |
| P7 | `POST /r/{public_token}/answers` | `review-questionnaire` | `{ session_token, answers: [{ question_id, option_ids?: [uuid], text? }] (1..100) }` | `QuestionnaireResponse` | 422 (text/option shape rules — see 3.1.2), 404 (question not in pinned set), 409 (already complete / no service) | `review.question_answered` (first time each) |
| P8 | `POST /r/{public_token}/questionnaire/complete` | `review-questionnaire` | `{ session_token }` | `{ state, already_complete: bool, google_review_url? }` | 409 (required unanswered / no service) | `review.questionnaire_completed` |
| P9 | `POST /r/{public_token}/feedback` | `review-completion` (60) | `{ session_token, text }` (real max **4000**; hard guard 20000) | `{ state: "PRIVATE_FEEDBACK_SUBMITTED", already_submitted: bool, submitted_at }` | 409 (rating not submitted / not PRIVATE route / can no longer submit), 422 (empty / too long) | `review.private_feedback_submitted` (first only) |
| P10 | `POST /r/{public_token}/words` | `review-completion` | `{ session_token, text? }` (real max **5000**; `text` **optional** since re-baseline, defaults to `""`) | `{ state: "REVIEW_COLLECTED", already_collected: bool, google_review_url?, submitted_at }` | 409 (rating not submitted / not GOOGLE / questionnaire not complete), 422 | `review.review_collected` (first only) |
| P11 | `POST /r/{public_token}/review` | `review-generation` (10/IP) **+ per‑session 3 / 300s** | `{ session_token }` | `GeneratedReviewResponse` (see 3.1.3) | 409 (not GOOGLE / not finished / no collected review / **"A review is already being generated"** — Redis lock loser), **429** (per‑session success cap **3** or attempt ceiling **10**), **502 `EXTERNAL_SERVICE_ERROR`** "AI review generation is not available" (session unchanged) | `review.review_generated` (real attempt only) |
| P12 | `POST /r/{public_token}/review/regenerate` | `review-generation` | `{ session_token }` | `GeneratedReviewResponse` | as P11; prior attempt + its edit retained | `review.review_generated` |
| P13 | `GET /r/{public_token}/review` | `review-generation` | `?session_token=` | `GeneratedReviewResponse` (`status: "ready"\|"none"\|"failed"`) | 404/410 | — |
| P14 | `PUT /r/{public_token}/review/text` | `review-generation` | `{ session_token, text }` (real max **1500** = `REVIEW_EDIT_MAX_LENGTH`) | `GeneratedReviewResponse` | 409 (no generation yet), 422 (empty / too long) | `review.review_edited` (first edit of that attempt) |
| P15 | `POST /r/{public_token}/review/copy` | `review-handoff` (30) | `{ session_token }` | `{ effective_text, char_count, source: "GENERATED"\|"EDITED", copied_at, copy_count }` | 409 (not GOOGLE / not `REVIEW_COLLECTED` / no current generated review) | `review.review_copied` (every call) |
| P16 | `POST /r/{public_token}/review/redirect` | `review-handoff` | `{ session_token }` | `{ google_review_url, redirected_at, redirect_count }` | **409** (no Google URL configured) + the P15 gates | `review.google_redirected` (every call) |
| P17 | `GET /r/{public_token}/review/handoff` | `review-handoff` | `?session_token=` | `{ copied, copied_at, copy_count, redirected, redirected_at, redirect_count, google_review_url_available }` | 404/410 | — |

> **Sendlo never submits to Google.** P16 returns the URL as **JSON**; the client performs the navigation. No automatic Google submission API exists or may be added.

#### 3.1.1 `QuestionnaireResponse`
```
{
  state: str,                              // SessionState value
  services: [ { id, slug, name, question_set_version_id, position } ],
  questions: [ {
    id, service_id, service_slug,
    kind: "SINGLE_SELECT" | "MULTI_SELECT" | "TEXT",
    prompt, position, is_required,
    max_length: int | null,
    options: [ { id, value, label, position } ],
    answer: object | null                   // shape depends on kind
  } ],
  question_count: int, answered_count: int, required_remaining: int
}
```

#### 3.1.2 Answer validation rules (`P7`, server‑enforced → 422)
- `TEXT`: `text` required & non‑empty; **no** `option_ids`; length ≤ question `max_length` (falls back to `REVIEW_ANSWER_TEXT_MAX_LENGTH` = 4000).
- `SINGLE_SELECT`: exactly **one** `option_id`; **no** `text`; option must belong to the question.
- `MULTI_SELECT`: **≥ 1** `option_id`; **no** `text`; options must belong to the question.

#### 3.1.3 `GeneratedReviewResponse`
```
{
  status: "ready" | "none" | "failed",
  review: {
    generated_text, edited_text, effective_text,   // effective = edited_text ?? generated_text
    char_count, provider, model, created_at, edited_at
  } | null,
  attempt: int | null,
  can_regenerate: bool,
  regenerations_remaining: int,
  already_generated: bool
}
```

#### 3.1.4 Session state machine (`review-service/app/models/enums.py`)
```
STARTED ──rating 4-5──▶ RATED (route=GOOGLE) ──select ≥1 service──▶ SERVICE_SELECTED
                                              ──first answer──▶ ANSWERING
                                              ──all required + complete──▶ QUESTIONNAIRE_COMPLETED
                                              ──submit own words──▶ REVIEW_COLLECTED  ── (generate/edit/copy/redirect all live here)
STARTED ──rating 1-3──▶ RATED (route=PRIVATE) ──submit feedback──▶ PRIVATE_FEEDBACK_SUBMITTED
COMPLETED / ABANDONED : reserved (RC-5 handoff completion / RC-7 stale sweep)
```
`generate/regenerate/edit/copy/redirect` do **not** change session state — they mutate a `generated_reviews` row while the session stays `REVIEW_COLLECTED`.

#### 3.1.5 Should the frontend call the public API directly?
**Yes** — it is designed for an anonymous browser client, same‑origin on `sendlo.one`. No BFF needed. Do **not** proxy it through the console/admin origin.

### 3.2 CONSOLE / owner API — `/api/v1/review/*` (creator JWT; default gateway vhost)

All routes require `Authorization: Bearer <creator JWT>`; ownership is enforced server‑side (`BusinessRepository.get_owned`) — a business/location/campaign not owned by the caller is **404** (never 403‑leaks existence).

**Businesses** (`console/businesses.py`) — `BusinessResponse = { id, name, description, niche, niche_id, is_active, created_at, updated_at }`
| Method / Path | Body | Notes |
|---|---|---|
| `POST /review/businesses` | `{ name (1..255), description? (≤8000), niche? (≤120), niche_id?: uuid }` | |
| `GET /review/businesses` | — | list (owner‑scoped) |
| `GET /review/businesses/{business_id}` | — | |
| `PATCH /review/businesses/{business_id}` | partial of create + `is_active?` | |
| `DELETE /review/businesses/{business_id}` | — | `message` only |

**Locations** (`console/locations.py`) — `LocationResponse = { id, business_id, name, address, area_served, google_review_url, is_active, created_at, updated_at }`
| Method / Path | Body |
|---|---|
| `POST /review/businesses/{business_id}/locations` | `{ name (1..255), address? (≤1024), area_served? (≤255), google_review_url? (≤2048) }` |
| `GET /review/businesses/{business_id}/locations` | — |
| `GET /review/locations/{location_id}` | — |
| `PATCH /review/locations/{location_id}` | partial + `is_active?` |
| `DELETE /review/locations/{location_id}` | — |

**Campaigns** (`console/campaigns.py`) — `CampaignResponse = { id, location_id, name, campaign_type, public_token, public_review_url, google_review_url, effective_google_review_url, is_active, settings: object, created_at, updated_at }`
| Method / Path | Body / Query | Notes |
|---|---|---|
| `POST /review/locations/{location_id}/campaigns` | `{ name, campaign_type: RECEPTION\|BILLING\|STAFF\|WHATSAPP\|OTHER (default OTHER), google_review_url?, settings?: object }` | `campaign_type` is a **reporting dimension only**, not behaviour |
| `GET /review/locations/{location_id}/campaigns` | — | |
| `GET /review/campaigns/{campaign_id}` | — | |
| `PATCH /review/campaigns/{campaign_id}` | partial + `is_active?` | |
| `POST /review/campaigns/{campaign_id}/activate` | — | → `CampaignResponse` |
| `POST /review/campaigns/{campaign_id}/deactivate` | — | deactivating serves customers a **410** on `/r/{token}` |
| `DELETE /review/campaigns/{campaign_id}` | — | |
| `GET /review/campaigns/{campaign_id}/qr?format=png\|svg` | — | **raw image body**, not the JSON envelope. Rendered fresh each call; nothing stored. |

**Business context** (`console/business_context.py`) — owner writes only the `BUSINESS_OWNER` layer.
`BusinessContextContent` (all optional): `brand_tone (≤255)`, `language (≤16)`, `preferred_terminology: object`, `services: string[]`, `products: string[]`, `areas_served: string[]`, `emphasize: string[]`, `avoid: string[]`, `seo_keywords: string[]`, `review_writing_preferences (≤8000)`, `additional_instructions (≤8000)`.
| Method / Path | Body | Response |
|---|---|---|
| `GET /review/businesses/{business_id}/context` | — | `{ versions: [BusinessContextVersionResponse], active_owner, active_super_admin }` |
| `POST /review/businesses/{business_id}/context` | `BusinessContextContent` | new `BUSINESS_OWNER` version, auto‑activated (history immutable) |
| `POST /review/businesses/{business_id}/context/{version_id}/activate` | — | re‑activate a prior version |

`BusinessContextVersionResponse` adds: `id, business_id, source (BUSINESS_OWNER\|SUPER_ADMIN), version: int, is_active, created_by_user_id, created_by_admin_id, created_at, updated_at`.

**Service adopt‑list** (`console/business_services.py`)
| Method / Path | Body | Response |
|---|---|---|
| `GET /review/businesses/{business_id}/services` | — | `{ niche_id: uuid\|null, services: [{ id, slug, name, description, position, is_enabled }] }` |
| `PUT /review/businesses/{business_id}/services` | `{ enabled_service_ids: [uuid] (≤100) }` | same shape (replaces the enabled set) |

**Per‑business questionnaire drafts** (`console/questionnaire_drafts.py`) — AI runs at **config time only**; publishing creates a **business‑scoped** `PUBLISHED` version and never mutates the global catalog template.
Base: `/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts`
| Method / Path | Body | Response |
|---|---|---|
| `POST {base}` | `{ objective?: str (≤2000) }` | `DraftVersionResponse` (see below) |
| `GET {base}` | — | `{ drafts: [DraftVersionSummary] }` |
| `GET {base}/{version_id}` | — | `DraftVersionResponse` |
| `POST {base}/{version_id}/publish` | — | `{ question_set_version_id, version, status, published_at, previous_version_id }` |
| `POST {base}/{version_id}/discard` | — | `{ question_set_version_id, status }` |

`DraftVersionSummary = { id, question_set_id, business_id, version, status (DRAFT\|PUBLISHED\|ARCHIVED), generated_by (MANUAL\|AI), generation_provider, generation_model, generation_input_hash, source_version_id, generated_at, created_at }`.
`DraftVersionResponse = DraftVersionSummary + { generation_input_snapshot: object, generation_prompt_tokens, generation_completion_tokens, question_count, questions: [{ id, kind, prompt, position, is_required, max_length, options: [{ id, value, label, position }] }] }`.

**Owner analytics (RC‑6)** (`console/analytics.py`) — read‑only, **content‑free** (only counts / categories / booleans / ratios / ISO dates). Common query: `business_id` (**required**), `campaign_id?`, `location_id?`, `period` (default `last_7_days`), `date_from?`, `date_to?`. Max range **366 days** → else 422.
| Method / Path | Response `data` |
|---|---|
| `GET /review/analytics/overview` | `{ date_from, date_to, campaigns_in_scope, totals: {str:int}, conversions: {str: {numerator, denominator, pct}}, deltas_vs_previous_period: {str: float\|null} }` |
| `GET /review/analytics/funnel` | `{ date_from, date_to, stages: [{ key, label, count, step_conversion_pct }], overall_conversion_pct }` |
| `GET /review/analytics/campaigns` (`location_id?` only) | `{ date_from, date_to, campaigns: [{ campaign_id, campaign_name, campaign_type, is_active, sessions_started, questionnaire_completed, reviews_collected, reviews_generated, reviews_copied, google_redirects, redirect_conversion_pct }] }` |
| `GET /review/analytics/timeseries?metric=<in TIMESERIES_METRICS>` | `{ metric, granularity, date_from, date_to, points: [{ date, value }] }` (422 if metric not allowed — the response’s own message lists valid metrics) |
| `GET /review/analytics/ratings` | `{ date_from, date_to, distribution: {"1".."5": int}, total, positive, negative, positive_pct, average }` |
| `GET /review/analytics/services` | `{ date_from, date_to, services: [{ service_id, service_slug, service_name, times_selected, sessions_completed, reviews_generated, reviews_copied }] }` |

**Should the console call `/api/v1/review/*` directly?** Yes — same pattern as every other `Sendlo` domain (`apiRequest(reviewApiUrl, "/review/…")`).

### 3.3 INTERNAL / Super Admin API — `/api/v1/internal/*` (ADMIN_SERVICE_CREDENTIAL; **no Nginx location**)

| Method / Path | Body | Response | Purpose |
|---|---|---|---|
| `GET /internal/review/ai/providers` | — | `{ providers: [{ id, provider, model, enabled, priority }] }` | read the global fallback chain |
| `PUT /internal/review/ai/providers` | `{ providers: [{ provider (1..16), model (1..128), enabled (bool), priority (int ≥ 0) }] (≤16) }` | same shape | **replace the entire ordered chain atomically**. `extra="forbid"` — an `api_key` (or any extra field) → **422**. API keys are env secrets, never accepted/stored/returned. `priority 0` = default / first tried. |
| `PUT /internal/review/businesses/{business_id}/context` | `BusinessContextContent` | `BusinessContextVersionResponse` | create + activate a **SUPER_ADMIN** context version (records `created_by_admin_id`); does not touch the owner layer |
| `PUT /internal/review/catalog` | `{ niche: {...}, services: [{...}] }` (`CatalogUpsertRequest`) | `{...}` upsert result | bulk‑upsert one niche + its services + published question‑set versions; never disturbs in‑progress sessions (pinned versions) |
| `POST /internal/review/catalog/services/{service_id}/questionnaire-drafts` | `{ objective? (≤2000), context: BusinessContextContent }` | `DraftVersionResponse` (`business_id: null`) | generate a **global** catalog questionnaire draft |
| `GET  …/questionnaire-drafts` | — | `{ drafts: [DraftVersionSummary] }` | |
| `GET  …/questionnaire-drafts/{version_id}` | — | `DraftVersionResponse` | |
| `POST …/questionnaire-drafts/{version_id}/publish` | — | `{ question_set_version_id, version, status, published_at, previous_version_id }` | publish global PUBLISHED version (archives previous) |
| `POST …/questionnaire-drafts/{version_id}/discard` | — | `{ question_set_version_id, status }` | |

**Should the Super Admin frontend call these directly? NO — impossible.** They have no Nginx location and require `ADMIN_SERVICE_CREDENTIAL` (a backend‑only secret). The browser must call **admin-service** (`/api/v1/admin/review/*`), which forwards to these with the credential — exactly the pattern admin-service already uses for notification‑service (`/api/v1/internal/templates/{id}/preview`). **Those admin-service proxy routes do not exist today → BACKEND GAP (§4).**

### 3.4 Health / ops (not a UI contract, but useful)
`GET /review/health` (public, on default vhost) → `{ database, redis, outbox_publishing, ai_generation }` booleans. `ai_generation` = *configuration readiness* only (no provider network call). Not authenticated, not a console contract — do not build owner UI on it; treat as an ops probe.

---

## 4. BACKEND API GAPS required for the desired frontend

> None of these are implemented here. Each is a candidate for a future backend phase.

| ID | Feature blocked | Missing endpoint(s) | Why the FE needs it | Closest existing | Proposed contract (sketch) | Priority | Belongs in |
|---|---|---|---|---|---|---|---|
| **GAP‑1** | Super Admin panel — **all of it** | `admin-service`: `GET/PUT /api/v1/admin/review/ai/providers`; `GET /api/v1/admin/review/catalog`, `PUT /api/v1/admin/review/catalog`; `.../catalog/services/{id}/questionnaire-drafts` (+`/{v}`,`/publish`,`/discard`); `PUT /api/v1/admin/review/businesses/{id}/context`; `GET /api/v1/admin/review/businesses` (lookup) | `sendlo-admin` can only reach `/api/v1/admin/*`; `review-service` `/internal/*` has no public route and needs `ADMIN_SERVICE_CREDENTIAL` | admin-service → notification-service proxy (`notification_service_client.py`) | New `review_service_client.py` in admin-service + a `review.py` router mirroring `/internal/review/*`, RBAC‑gated, audited | **P0** for Super Admin work | dedicated backend phase (e.g. "AS‑REVIEW‑1") |
| **GAP‑2** | Super Admin RBAC | admin-service permission codes + role seeds: `review_ai.read` / `review_ai.manage`, `review_catalog.read` / `review_catalog.manage`, `review_context.manage` | `PermissionRoute` + `lib/nav.ts` gate on codes; none exist for review | existing `features.read`, `notifications.read` | add to permission catalog + default super‑admin role | **P0** (with GAP‑1) | same phase as GAP‑1 |
| **GAP‑3** | Owner "Reviews / Feedback" content screens | `GET /review/businesses/{id}/generated-reviews` (list, paginated, filters: campaign/location/date/status); `GET /review/businesses/{id}/private-feedback` (list); `GET /review/businesses/{id}/review-collections` (customer own words) | RC‑6 analytics is content‑free by design; owners still need to **read** the actual generated reviews and private feedback to act on them | `analytics/*` (counts only) | Read‑only, respects RC‑7 redaction (`[redacted]` past retention), no cross‑business leakage, `metadata.total` pagination | **P1** — needs a product decision on PII exposure & retention wording first | future RC phase (e.g. "RC‑11 Owner Inbox") |
| **GAP‑4** | Owner questionnaire **preview** (published, no draft) | `GET /review/businesses/{id}/services/{sid}/questionnaire` → current effective published version (business override or global) with questions | Owner should preview what customers will actually see without generating a draft or a live session | `questionnaire-drafts/{v}` (draft only); public `GET /r/{token}/questionnaire` (needs a session) | Return `{ source: "BUSINESS"\|"CATALOG", version, questions: [...] }` | **P1** | small RC follow‑up |
| **GAP‑5** | Business niche selection | `GET /review/niches` (+ optionally `GET /review/niches/{id}/services`) for the console | `POST /review/businesses` accepts `niche_id` and the service adopt‑list depends on the business’s niche, but the console has **no way to discover valid niche IDs** | `business_services` response exposes a (nullable) `niche_id` but no catalog list | Read‑only list `{ niches: [{ id, slug, name, service_count }] }` | **P1** (adopt‑list unusable without it unless niche is set some other way) | small RC follow‑up |
| **GAP‑6** | Universal customer session restore | `GET /r/{public_token}/session?session_token=` → `{ state, route, rating, expires_at }` | On refresh/return, the collector must resume at the right step. Today it must guess and call the step‑specific GET; the **PRIVATE** branch has **no GET at all** after rating | `GET /r/{token}/questionnaire` / `/review` / `/review/handoff` (branch‑specific) | Tiny read endpoint, IP‑rate‑limited like the rest | **P2** — client can work around with branch probing, but this removes the hack | small RC follow‑up |
| **GAP‑7** | Owner "campaign kit" convenience | `GET /review/campaigns/{id}/kit` (short link + QR variants + poster) or a documented `settings` schema | Nice‑to‑have for print/handout; `settings` is an undocumented free dict | `GET …/qr` (single image) | Optional | **P3 / DEFERRED** | later |
| **GAP‑8** | CORS for cross‑origin console/admin → review | Nginx/`app_factory` CORS allowlist must include the collector, console, and admin origins if any of them call `review-service` cross‑origin | If the collector is **not** same‑origin on `sendlo.one`, or the console calls `/api/v1/review` on a different host than it is served from | `create_app` CORS config (verify) | Add origins to allowlist; keep `sendlo.one` collector **same‑origin** to avoid this entirely | **P1 (deployment)** | infra config, not code |

---

## 5. UI screen inventory

### 5.1 Customer (persona: **Reviewer**, unauthenticated, mobile‑first)

| ID | Name | Route (proposed) | Purpose | Primary actions | API deps | Key states | Responsive | a11y focus | Analytics (FE‑safe) | Priority | Backend gap |
|---|---|---|---|---|---|---|---|---|---|---|---|
| C‑01 | Landing + Rating | `/r/[token]` | Show business/campaign, capture 1–5★ | pick rating | P1, P2, P3 | loading / ready / 404 / 410‑inactive / rate‑limited / submitting | single column, thumb‑reachable stars, sticky CTA | star group = radiogroup, labelled; live region on route decision | `collector_landing_viewed`, `collector_rating_selected` | P0 | — |
| C‑02 | Service selection | `/r/[token]/services` | Pick service(s) used (GOOGLE route) | multi‑select, continue | P4, P5 | loading / empty (no services) / ready / validation / 409 locked | checkable list, large targets | checkbox group, error text `aria-describedby` | `collector_services_selected` | P0 | GAP‑5 affects owner setup, not this screen |
| C‑03 | Questionnaire | `/r/[token]/questions` | Answer pinned questions | answer, next/prev, submit | P6, P7, P8 | loading / per‑question validation / saving / complete / 409 | one question per view or short scroll; sticky progress | each question labelled; `required_remaining` announced; focus moves to first error | `collector_question_answered` (no answer text), `collector_questionnaire_completed` | P0 | GAP‑4 (owner preview only) |
| C‑04 | Your words | `/r/[token]/your-words` | Free‑text experience (≤5000) | type, submit | P10 | idle / char‑count / validation / submitting / `already_collected` | textarea autosize, sticky submit | textarea labelled, counter `aria-live=polite` (throttled) | `collector_words_submitted` (length only) | P0 | — |
| C‑05 | Review preview + edit | `/r/[token]/review` | Generate, view, edit, regenerate | generate, edit, regenerate, continue | P11, P13, P12, P14 | none / generating (spinner + reassurance) / ready / failed (502) / edited / cap‑reached (429) / lock‑busy (409) | full‑width text, sticky action bar | `role="status"` during generation; edit textarea labelled; regenerate disabled state announced | `collector_review_generated`, `collector_review_regenerated`, `collector_review_edited` (no text) | P0 | — |
| C‑06 | Copy + Google handoff | `/r/[token]/review` (same screen, terminal actions) or `/r/[token]/done` | Copy text, open Google | copy, "Continue to Google" | P15, P16, P17 | ready / copied (confirmed) / redirecting / no‑URL (409 → copy‑only) | two stacked buttons, copy primary | copy success in live region ("Review copied"); link text explicit ("Open Google Reviews"), `rel="noopener"` | `collector_review_copied`, `collector_google_opened` | P0 | — |
| C‑07 | Private feedback | `/r/[token]/feedback` | Free‑text private feedback (≤4000), 1–3★ | type, submit | P9 | idle / validation / submitting / `already_submitted` | textarea + sticky submit | labelled textarea, counter live region | `collector_private_feedback_submitted` (length only) | P0 | — |
| C‑08 | Completion (thank‑you) | `/r/[token]/done` | Terminal confirmation per branch | (none / "done") | P17 or none | private‑done / google‑done | centered, minimal | `role="status"` heading; focus to heading | `collector_completed` | P0 | — |
| C‑09 | Page inactive | `/r/[token]` (410 render) | Explain retired QR | (none) | P1 → 410 | static | centered message | heading focus | `collector_inactive_shown` | P0 | — |
| C‑10 | Session expired | in‑flow (410 render) | Offer fresh start | "Start over" (new P2) | any → 410 | static + retry | centered | heading focus | `collector_session_expired` | P0 | GAP‑6 makes detection cleaner |
| C‑11 | Not found | `/r/[token]` (404) / `/r/*` | Unknown token | (none) | P1 → 404 | static | centered | heading focus | `collector_not_found` | P0 | — |
| C‑12 | Rate limited | in‑flow (429 render) | Ask to slow down | "Try again" | any → 429 | static + retry timer | inline banner or full screen | `role="alert"` | `collector_rate_limited` | P0 | — |
| C‑13 | Offline / network | in‑flow overlay | Connection lost | auto‑retry / manual retry | any (status 0) | overlay | non‑blocking banner | `role="status"` | `collector_offline` | P1 | — |

### 5.2 Business Owner (persona: **Creator**, creator JWT, desktop‑first, mobile‑usable)

| ID | Name | Route (proposed, under `(protected)/reviews`) | Purpose | Primary actions | API deps | Empty state | Loading | Destructive confirm | Priority | Backend gap |
|---|---|---|---|---|---|---|---|---|---|---|
| O‑01 | Reviews home / business picker | `/reviews` | Choose/create a business; at‑a‑glance | select business, new business | `GET /review/businesses`, `GET /review/analytics/overview` | "Create your first business" CTA | skeleton cards | — | P0 | — |
| O‑02 | Business create/edit | `/reviews/businesses/new`, `/reviews/businesses/[id]` | Name, description, niche (+ logo / welcome image — see Re-baseline) | save, delete | `POST/GET/PATCH/DELETE /review/businesses`, ~~`GET /review/niches`~~ **`GET /review/catalog`** (Re-baseline) | — | form skeleton | delete → typed‑name confirm dialog | P0 | **GAP‑5** (niche list) |
| O‑03 | Locations list + editor | `/reviews/businesses/[id]/locations` (+`/new`, `/[locId]`) | Address, area served, default Google URL | CRUD, activate/deactivate | `…/locations` CRUD | "Add a location" | table skeleton | delete confirm; deactivate warning ("customers see a closed page") | P0 | — |
| O‑04 | Campaigns list + editor | `/reviews/businesses/[id]/locations/[locId]/campaigns` (+`/new`, `/[cId]`) | Placement, Google URL override, settings | CRUD, activate/deactivate | `…/campaigns` CRUD | "Create a campaign" | table skeleton | delete confirm; deactivate warning | P0 | GAP‑7 (kit) |
| O‑05 | Campaign QR + link | `/reviews/…/campaigns/[cId]` (tab) | Show/download QR, copy public link | download PNG/SVG, copy link, print | `GET …/campaigns/{id}/qr?format=`, `public_review_url` from `CampaignResponse` | disabled if campaign inactive | image skeleton | — | P0 | — |
| O‑06 | Service adopt‑list | `/reviews/businesses/[id]/services` | Toggle which niche services are live | toggle, save | `GET/PUT /review/businesses/{id}/services` | "This business has no niche yet" → link O‑02 | list skeleton | unsaved‑changes guard | P1 | **GAP‑5** |
| O‑07 | Questionnaire drafts (per service) | `/reviews/businesses/[id]/services/[sid]/questionnaire` | Generate with AI, review, publish, history | generate, open draft, publish, discard | `questionnaire-drafts` CRUD + publish/discard | "No drafts yet — generate one" | list skeleton; **generation may take seconds** → progress | publish confirm ("replaces the live questionnaire"); discard confirm | P1 | GAP‑4 (published preview) |
| O‑08 | Questionnaire draft detail | `/reviews/…/questionnaire/[versionId]` | Inspect questions/options before publish | publish, discard, back | `GET …/questionnaire-drafts/{v}` | — | detail skeleton | publish confirm | P1 | — |
| O‑09 | Business context editor | `/reviews/businesses/[id]/context` | Brand tone, terminology, emphasize/avoid, SEO, instructions | save (new version), view history, re‑activate a version, view super‑admin layer (read‑only) | `GET/POST …/context`, `…/context/{v}/activate` | prefilled empty form | form skeleton | re‑activate confirm | P1 | — |
| O‑10 | Review analytics | `/reviews/analytics` | Overview / funnel / campaigns / timeseries / ratings / services | change business, scope (campaign/location), period | all `GET /review/analytics/*` | "No data in this range" | chart skeletons | — | P1 | — |
| O‑11 | Reviews & feedback inbox | `/reviews/inbox` | Read generated reviews + private feedback | filter, open (**no** "mark handled" endpoint exists) | **Now implemented:** `GET /review/reviews` + `GET /review/feedback` (Re-baseline) | blocked screen ("Coming soon" / hidden) | — | — | P2 | **GAP‑3** (whole screen blocked) |
| O‑12 | Reviews settings | `/reviews/settings` or folded into O‑02/O‑04 | Public review destination, defaults | edit | `PATCH …/campaigns`, `PATCH …/locations` | — | — | — | P2 | — |

### 5.3 Super Admin (persona: **Super Admin**, admin JWT + permission; **every screen blocked by GAP‑1/GAP‑2**)

| ID | Name | Route (proposed) | Purpose | API deps (via admin-service proxy — **do not exist**) | Permission (proposed) | Priority | Backend gap |
|---|---|---|---|---|---|---|---|
| A‑01 | AI provider chain | `/review/ai-providers` | View/edit the ordered fallback chain (provider, model, enabled, priority; priority 0 = default) | `GET/PUT /api/v1/admin/review/ai/providers` | `review_ai.read` / `review_ai.manage` | P0 (of Super Admin scope) | **GAP‑1, GAP‑2** |
| A‑02 | Catalog — niches & services | `/review/catalog` | Bulk‑upsert one niche + its services + published question sets | `GET/PUT /api/v1/admin/review/catalog` | `review_catalog.read` / `review_catalog.manage` | P1 | **GAP‑1, GAP‑2** |
| A‑03 | Global questionnaire drafts | `/review/catalog/services/[serviceId]/questionnaire` | Generate/review/publish/discard the **global** questionnaire for a service | `.../admin/review/catalog/services/{id}/questionnaire-drafts` (+`/{v}`, `/publish`, `/discard`) | `review_catalog.manage` | P1 | **GAP‑1, GAP‑2** |
| A‑04 | Super‑admin business context override | `/review/businesses/[businessId]/context` | Author the `SUPER_ADMIN` context layer for a specific business | `PUT /api/v1/admin/review/businesses/{id}/context`; `GET /api/v1/admin/review/businesses` (to find the business) | `review_context.manage` | P2 | **GAP‑1, GAP‑2** (+ business lookup) |
| A‑05 | Review service health | `/review/health` panel (optional) | Show `database/redis/outbox_publishing/ai_generation` | `GET /review/health` (already public) or an admin proxy | `review_ai.read` | P3 | none (or trivial proxy) |

---

## 6. Traceability matrix (capability → endpoint → route → screen → role → state → test → acceptance)

| Backend capability | API endpoint(s) | Frontend route | Screen | Role | Critical states | Test (id, see plan §21) | Acceptance criterion |
|---|---|---|---|---|---|---|---|
| Campaign landing | `GET /r/{t}` | `/r/[token]` | C‑01 | Reviewer | ready / 404 / 410 / rate‑limited | E2E‑C1, U‑C1 | Valid token renders business+campaign; unknown→C‑11; inactive→C‑09 |
| Start session | `POST /r/{t}/session` | `/r/[token]` | C‑01 | Reviewer | success / 410 | E2E‑C1 | `session_token` persisted to `sessionStorage[token]`; survives reload |
| Rating + routing | `POST /r/{t}/rating` | `/r/[token]` | C‑01 | Reviewer | RATED‑GOOGLE / RATED‑PRIVATE / 409 replay / 410 expired | E2E‑C2, U‑SM1 | 4–5★→C‑02; 1–3★→C‑07; second submit→409 handled as "already rated, resume" |
| Service selection | `GET/POST /r/{t}/services` | `/r/[token]/services` | C‑02 | Reviewer | empty / selected / 409 locked | E2E‑C3 | ≥1 required; pinned versions reflected in C‑03 |
| Dynamic questionnaire | `GET /r/{t}/questionnaire`, `POST /r/{t}/answers`, `POST /r/{t}/questionnaire/complete` | `/r/[token]/questions` | C‑03 | Reviewer | validation per kind / saving / complete / 409 | E2E‑C4, U‑ANS1..3 | All `is_required` answered before complete; `required_remaining` announced |
| Customer words | `POST /r/{t}/words` | `/r/[token]/your-words` | C‑04 | Reviewer | validation / submitting / already_collected | E2E‑C5 | ≤5000 enforced client + server; replay shows "already submitted" |
| AI review generation | `POST /r/{t}/review`, `POST …/regenerate`, `GET …/review` | `/r/[token]/review` | C‑05 | Reviewer | generating / ready / 502 / 429 cap / 409 lock | E2E‑C6, E2E‑ERR‑502 | 502 shows retry, session intact; `regenerations_remaining` gates the button |
| Edit review | `PUT /r/{t}/review/text` | `/r/[token]/review` | C‑05 | Reviewer | editing / saved / 422 | E2E‑C7 | Edit ≤1500; `effective_text` = edit; original untouched |
| Copy | `POST /r/{t}/review/copy` | `/r/[token]/review` | C‑06 | Reviewer | copied / error | E2E‑C8 | Clipboard write + "Review copied" live region; **no** "posted to Google" wording |
| Google handoff | `POST /r/{t}/review/redirect`, `GET …/handoff` | `/r/[token]/review` | C‑06 | Reviewer | url‑available / 409 no‑url / redirecting | E2E‑C9 | Client navigates to returned URL (`window.open`/`location`), `rel=noopener`; 409→copy‑only mode |
| Private feedback | `POST /r/{t}/feedback` | `/r/[token]/feedback` | C‑07 | Reviewer | validation / submitting / already_submitted | E2E‑C10 | ≤4000; no Google URL shown on this branch |
| Business CRUD | `/review/businesses/*` | `/reviews/businesses/*` | O‑01/02 | Creator | list / empty / form / 404 | E2E‑O1, U‑O1 | Owner sees only own businesses; delete requires typed confirm |
| Location CRUD | `/review/…/locations/*` | `/reviews/…/locations/*` | O‑03 | Creator | list / form / deactivate | E2E‑O2 | Deactivate shows customer‑impact warning |
| Campaign CRUD + activation | `/review/…/campaigns/*` (+activate/deactivate) | `/reviews/…/campaigns/*` | O‑04 | Creator | list / form / active toggle | E2E‑O3 | `public_review_url` shown; deactivate → customers get 410 (documented) |
| QR | `GET /review/campaigns/{id}/qr` | campaign detail | O‑05 | Creator | image / download | E2E‑O4 | PNG + SVG download; copy link; print stylesheet |
| Service adopt‑list | `GET/PUT /review/businesses/{id}/services` | `/reviews/businesses/[id]/services` | O‑06 | Creator | list / no‑niche / unsaved guard | E2E‑O5 | Toggle+save reflected in customer C‑02 |
| Questionnaire AI drafts | `questionnaire-drafts` (+publish/discard) | `/reviews/…/questionnaire` | O‑07/08 | Creator | generating / draft / published / history | E2E‑O6 | Generate→review→publish; publish confirm; in‑progress sessions unaffected (documented) |
| Business context | `GET/POST /review/businesses/{id}/context` (+activate) | `/reviews/businesses/[id]/context` | O‑09 | Creator | form / history / super‑admin read‑only | E2E‑O7 | New version auto‑active; can re‑activate a prior version |
| Owner analytics | `GET /review/analytics/*` | `/reviews/analytics` | O‑10 | Creator | data / empty / range‑cap 422 | E2E‑O8 | Period + campaign/location scoping; >366d shows validation message |
| AI provider chain | `admin-service` proxy → `/internal/review/ai/providers` | `/review/ai-providers` | A‑01 | Super Admin (`review_ai.manage`) | list / edit / 422 (api_key rejected) / saved | E2E‑A1 | **Blocked: GAP‑1/2.** Spec only. PUT replaces chain atomically; priority 0 = default |
| Global catalog | `admin-service` proxy → `/internal/review/catalog` | `/review/catalog` | A‑02/03 | Super Admin (`review_catalog.manage`) | list / upsert / publish | E2E‑A2 | **Blocked: GAP‑1/2.** Spec only |
| Super‑admin context | `admin-service` proxy → `/internal/review/businesses/{id}/context` | `/review/businesses/[id]/context` | A‑04 | Super Admin (`review_context.manage`) | form / saved | E2E‑A3 | **Blocked: GAP‑1/2.** Spec only |

---

## 7. Role / authorization matrix

| Route / action | AuthN required | Credential | Ownership / scope check | Public token | Allowed for | Denied response |
|---|---|---|---|---|---|---|
| `GET /r/{token}` and all `/r/*` | **No** | none | none | required (opaque, in URL) | anyone (IP‑rate‑limited) | 404 unknown / 410 inactive / 429 |
| `POST /r/{token}/session` etc. (mutations) | No | `session_token` in body (bearer‑of‑token) | server binds session↔campaign | required | holder of the session_token | 404 / 410 / 409 / 422 / 429 |
| `/api/v1/review/*` (console) | **Yes** | creator JWT (auth‑service) | `BusinessRepository.get_owned` — resource must belong to `sub` | n/a | the owning creator | 401 (no/expired JWT) / 404 (not owned — no existence leak) / 422 |
| `GET /review/campaigns/{id}/qr` | Yes | creator JWT | ownership | n/a | owner | 401 / 404 |
| `/api/v1/internal/review/*` | **Yes (service‑to‑service)** | `ADMIN_SERVICE_CREDENTIAL` header | none (global config) | n/a | admin‑service only | 401 / 422 (`extra="forbid"`, e.g. `api_key`) |
| `/api/v1/admin/review/*` (**GAP‑1**) | Yes | admin JWT | RBAC permission code (**GAP‑2**) + audit log | n/a | Super Admin with `review_*` permission | 401 / 403 (missing permission) |
| Frontend route guards | — | — | — | — | — | Console: redirect `/login` when `status==="unauthenticated"`. Admin: `PermissionRoute` renders 403 view when `!hasPermission(code)`. **UI hiding is never the authorization boundary — the backend is.** |

---

## 8. Final audit report

### Repository
- **Business console:** `products/Sendlo` — Next.js **15.5.20**, App Router, React 19, TypeScript; build `next build`; package manager **npm**; frontend root `src/`.
- **Super Admin:** `products/sendlo-admin` — **Vite 8** + React 19 + react-router-dom 7, TypeScript; build `tsc -b && vite build`; npm; root `src/`.
- **Customer collector:** **does not exist** — greenfield (recommended: new Next.js app `products/sendlo-collector`, see plan §6).
- **Branch / HEAD (backend, this audit’s baseline):** `main` @ `8af4a0a` — working tree clean before this doc set was written.
- **Working tree after this task:** three new files under `docs/` only (this file + the two companions). No source/schema/API/dependency changes.

### Existing frontend
- **Completed capabilities:** auth, app shells, navigation, dashboards, settings, billing, Instagram automation (console); users/plans/subscriptions/payments/features/notifications/automations/audit (admin).
- **Missing capabilities:** **the entire Review Collector** across all three personas — no customer flow, no owner businesses/locations/campaigns/questionnaires/context/analytics screens, no Super Admin AI/catalog screens.
- **Reusable architecture:** `apiRequest`/`ApiError`/envelope + `qk` + `api/`→`hooks/` layering + `ChannelWorkspaceLayout` + shared components + Tailwind tokens (console); `apiClient`/`unwrap*` + `PermissionRoute` + `GenericResourceTable`/`Pagination` + richer `ui/*` (admin).
- **Technical risks:** no test/E2E/a11y tooling in either repo; `Sendlo` `ui/*` primitive set is incomplete; `sendlo-admin` API client is hard‑scoped to `/api/v1/admin` (Super Admin work blocked on backend proxy); collector needs a brand‑new deploy target on `sendlo.one`.

### Customer
- **Route architecture:** `sendlo.one/r/[token]` entry → nested step segments (`/services`, `/questions`, `/your-words`, `/review`, `/feedback`, `/done`) with server‑state‑driven guard redirects; `session_token` in `sessionStorage` keyed by token. Terminal error screens for 404 / 410‑inactive / 410‑expired / 429 / offline.
- **Screens:** C‑01…C‑13 (see §5.1).
- **States:** per screen — loading, ready, validation, API error, expired (410), inactive (410), duplicate/replay (409 → resume), rate‑limited (429), generating, generation‑failed (502), retry, completed.
- **API mapping:** P1–P17 (§3.1). Client calls the public API **directly, same‑origin** on `sendlo.one`.

### Business Owner
- **Screens:** O‑01…O‑12 (see §5.2), delivered as a `/reviews` `ChannelWorkspaceLayout` workspace inside `Sendlo` (the console already reserves `/reviews` in `nav-items.ts`).
- **Capabilities:** businesses, locations, campaigns + QR, service adopt‑list, per‑business AI questionnaire drafts + publish, business context (owner layer + read‑only super‑admin layer), RC‑6 analytics.
- **API mapping:** §3.2. Direct `apiRequest(reviewApiUrl, "/review/…")` with creator JWT.
- **Blocked:** O‑11 "Reviews & feedback inbox" (needs **GAP‑3**); O‑06/O‑02 niche picker (needs **GAP‑5**); O‑07 published preview (nice‑to‑have **GAP‑4**).

### Super Admin
- **Screens:** A‑01…A‑05 (see §5.3), delivered inside `sendlo-admin`.
- **Capabilities:** global AI provider fallback chain; global catalog (niches/services) + global questionnaires; super‑admin business context override; (optional) review‑service health.
- **API mapping:** review-service `/internal/review/*` exists and is complete, **but** is unreachable from a browser.
- **Blocked:** **all screens** — requires **GAP‑1** (admin-service → review-service proxy routes + client) and **GAP‑2** (RBAC permission codes + role seeds).

### Backend gaps
| ID | Priority | Reason |
|---|---|---|
| GAP‑1 admin-service review proxy | **P0** (Super Admin) | `/internal/*` has no public route; browser cannot hold `ADMIN_SERVICE_CREDENTIAL` |
| GAP‑2 admin RBAC codes for review | **P0** (Super Admin) | route + nav guards need permission codes; none exist |
| GAP‑3 owner reviews/feedback content list | **P1** | RC‑6 analytics is content‑free by design; owners still need to read the text |
| GAP‑4 owner published‑questionnaire preview | **P1** | no non‑draft, session‑free way to preview |
| GAP‑5 console niche catalog list | **P1** | `niche_id` is required for the adopt‑list to work but not discoverable |
| GAP‑6 universal customer session‑restore endpoint | **P2** | PRIVATE branch has no GET after rating; refresh resume needs branch probing |
| GAP‑7 campaign kit / `settings` schema | **P3 / deferred** | convenience only |
| GAP‑8 CORS allowlist for cross‑origin callers | **P1 (deployment)** | only if collector/console are not same‑origin with the API they call |

### Proposed phases (see plan §24 and the phase‑prompts document)
- **FRONTEND‑0** — Audit + architecture lock (this doc set; approval gate).
- **FRONTEND‑1** — Foundations: collector app scaffold, `/reviews` console workspace scaffold, shared review API/types layer, missing `ui/*` primitives, test + a11y tooling, env wiring.
- **FRONTEND‑2** — Customer Review Collector (C‑01…C‑13), both branches, full state machine, offline/retry, a11y, E2E.
- **FRONTEND‑3** — Business Owner panel: businesses / locations / campaigns + QR / service adopt‑list / context (O‑01…O‑06, O‑09, O‑12).
- **FRONTEND‑4** — Business Owner: questionnaire AI drafts + publish (O‑07/O‑08) and RC‑6 analytics (O‑10).
- **FRONTEND‑5** — Super Admin panel (A‑01…A‑05). **Depends on GAP‑1 + GAP‑2 landing first** — otherwise deliver as disabled/"pending backend" screens behind a flag.
- **FRONTEND‑6** — Analytics polish, accessibility & responsive hardening, performance, full E2E matrix, production QA / release audit.
- **Sequence:** 0 → 1 → 2 → 3 → 4 → (GAP‑1/2) → 5 → 6. FRONTEND‑3/4 may run in parallel with FRONTEND‑2 after FRONTEND‑1. FRONTEND‑5 is gated on backend.
- **Dependencies:** all of FRONTEND‑1 blocks 2/3/4. GAP‑3/4/5 partially block sub‑screens of FRONTEND‑3/4 (deliver the rest; stub the blocked screen). GAP‑1/2 fully block FRONTEND‑5.

### Documentation created
- `docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md` (this file)
- `docs/FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md`
- `docs/FRONTEND_REVIEW_COLLECTOR_PHASE_PROMPTS.md`

### Validation
- **Docs internally consistent:** the endpoint inventory (§3), screen inventory (§5), traceability (§6), auth matrix (§7), and the plan/phase‑prompt documents cross‑reference the same IDs (P1–P17, C‑*, O‑*, A‑*, GAP‑*).
- **API mappings verified against code:** every endpoint, request field, response field, status code, rate‑limit scope, emitted event, and error message in §3 was read from `review-service/app/api/v1/**`, `review-service/app/schemas/**`, `review-service/app/models/enums.py`, `review-service/app/services/**`, `shared-lib/sendlo_shared/{responses,exceptions}/**`, and `infra/nginx/conf.d/sendlo.conf`.
- **No invented endpoints:** everything the UI needs that does not exist is in §4 as a labelled **BACKEND GAP**, with an explicit "do not implement" note.
- **No source implementation performed:** no frontend/backend/schema/API/dependency files were created or modified. Only three `docs/*.md` files were added.

### Git
- Backend repo working tree: **unchanged except three new `docs/*.md` files** (documentation deliverable per the task). No code, schema, migration, API, `package.json`, or lockfile touched. Frontend repos (`Sendlo`, `sendlo-admin`, `Sendlo-App`, `sendlo-website`): **not modified**.

---

**FRONTEND AUDIT + IMPLEMENTATION SPECIFICATION COMPLETE — IMPLEMENTATION NOT STARTED.**
