# Sendlo Admin Panel — Frontend Kickoff Prompt

> Copy everything below this line and hand it to whoever is building the Admin Panel frontend — a
> dedicated web team, or an AI coding assistant pairing with one. It's written to be pasted as-is into a
> kickoff doc, a Jira epic description, or the first message of an AI coding session. It is the Admin
> Panel's counterpart to [`FRONTEND_TEAM_KICKOFF_PROMPT.md`](FRONTEND_TEAM_KICKOFF_PROMPT.md) (the
> creator-facing app's kickoff prompt) — **do not reuse that prompt or its codebase for this.** These are
> two separate applications with two separate JWT trust domains.

---

## 1. What you're building

You are building the **Admin Panel** — an internal, browser-only web dashboard for Sendlo platform
operators (not creators) to: view platform-wide analytics, look up creator accounts, author and edit
pricing plans, view subscriptions and payments across every user, manage other admin accounts and their
roles, and review the admin action log. This is a separate application from the creator-facing Sendlo app —
separate login, separate JWT trust domain, separate backend service (`admin-service`), no shared codebase,
no shared token storage.

**The backend already exists and is fully built.** `admin-service` (a FastAPI service) plus the
admin-scoped `/api/v1/internal/*` routes it calls in `auth-service`/`payment-service`, and
`analytics-service`'s `/platform-analytics/*`, are all live, tested, and documented. **Your job is the
client only** — do not modify backend code, and do not design around features the backend doesn't have.
This is a genuinely small backend surface: 9 permission codes, 6 fixed roles, roughly 20 endpoints total.
Read the docs below before assuming anything is missing — most "obvious admin panel features" (user
suspend/ban, subscription cancel, refund issuing, custom roles) are **deliberately not built** in this MVP;
see §2's non-negotiable rule 2.

There is no mobile counterpart to build — web only.

## 2. Ground truth — read this before writing any code

All backend facts you need are already documented, generated directly from reading the backend source (not
from a spec sheet, not from assumptions):

- **[`docs/admin-frontend-integration/`](admin-frontend-integration/README.md)** — **the primary
  reference.** 5 chapters plus a README index: overview/auth, RBAC/permissions, the full API reference,
  TypeScript data models, and a screens/errors/checklist chapter. Read this front to back before starting,
  then keep it open as you build each screen.
- **[`docs/ADMIN_BACKEND_AUDIT_REPORT.md`](ADMIN_BACKEND_AUDIT_REPORT.md)** — a code-grounded audit of real
  gaps and non-obvious behaviors (no refresh-token flow, no admin password reset, a plan-pricing audit-log
  visibility gap, RBAC quirks). **Read this before designing the auth layer or the Audit Logs screen** —
  several "normal admin panel" assumptions (silent token refresh, a complete audit trail, self-service
  password reset) do not hold here, and building against those assumptions will produce a UI that promises
  things the backend can't deliver.

### Non-negotiable rules

1. **Never invent an endpoint, field, status code, or behavior.** Every real endpoint is documented in
   [`03-api-reference.md`](admin-frontend-integration/03-api-reference.md). If it's not there, it doesn't
   exist. This backend is small enough that "probably also has X" is almost always wrong — check first.
2. **Do not build screens/actions for anything confirmed out of scope**: user suspend/ban/edit,
   subscription cancel/refund, payment refund-issuing, custom role creation or permission editing, any
   cross-service audit view beyond admin-service's own identity actions. See the audit report §7 for the
   confirmed list, cited directly from backend docstrings, not inferred.
3. **This app's auth is structurally different from a typical SPA** — no refresh token, no logout
   endpoint, no password reset. Build the session layer per
   [Chapter 1.5](admin-frontend-integration/01-overview-and-auth.md#15-there-is-no-refresh-flow--design-the-session-layer-around-that-not-around-it),
   not around a pattern borrowed from another app (including Sendlo's own creator-facing frontend, which
   *does* have refresh/rotation — don't port that logic here, it has nothing to call).
4. **RBAC gates both routes and UI elements**, driven entirely by `GET /me`'s live `permissions` array —
   never hardcode a role→permission table. See
   [Chapter 2](admin-frontend-integration/02-rbac-and-permissions.md).
5. **Match field names and types exactly** as given in
   [Chapter 4](admin-frontend-integration/04-data-models-typescript.md) — `snake_case`, exact nullability.
   Don't "clean up" the wire format inside the `api/` layer.
6. **The response envelope is universal**: every endpoint returns
   `{success, message, data, errors, metadata}`. Unwrap it in exactly one place, and branch error handling
   on `error_code`/status per [Chapter 5.1](admin-frontend-integration/05-screens-errors-and-checklist.md#51-the-error-envelope-and-how-to-branch-on-it)
   — never on message text.
7. **If something genuinely isn't covered by the docs, stop and ask — don't guess.** Flag the gap
   explicitly (which chapter you checked, what's missing) rather than inventing a contract and moving on.
   Given how small and fully-enumerated this backend is, an uncovered case is more likely a real product
   decision to raise than a documentation miss.

## 3. Stack recommendation (not mandatory)

No existing admin-panel frontend code exists in this repo to match conventions against — you're starting
from zero. A React SPA (Vite) or a Next.js app both work well; Next.js keeps stack parity with the
creator-facing web app if the same team maintains both, but SSR buys little for an internal,
always-authenticated tool. Whichever you choose:

- An admin-UI component kit (e.g. shadcn/ui, Ant Design, Mantine) will save real time here — this is a
  data-table-and-form-heavy app (6 of 8 screens in Chapter 5.2 are paginated lists or CRUD forms), not a
  place to hand-roll a design system.
- React Query (or equivalent) for server state — every list screen needs pagination-aware caching, and
  several screens need client-side joins across endpoints (Chapter 4.4/4.5's `user_id`/`plan_id`
  resolution) that benefit from a shared query cache rather than one-off fetches.

## 4. Build order

| Phase | Deliverable | Primary chapters |
|---|---|---|
| **0 — Foundation** | Project scaffold, isolated `api/` layer (envelope unwrapping, error normalization), the `useAuth`/`me` hook, route guards driven by live permissions, TypeScript models | Ch. 1, 2.2, 4, 5.1 |
| **1 — Auth** | Login screen, session storage, 401→redirect-to-login handling (no refresh logic), the bootstrap screen (likely ops-only, not main nav) | Ch. 1 in full |
| **2 — Dashboard** | Overview + the five metric tabs, period selector (including `custom` date range), gauge-vs-flow-metric-aware charting | Ch. 3.1, 4.8 |
| **3 — Users** | Read-only list + detail, search | Ch. 3.2, 4.2 |
| **4 — Plans** | List, create form, edit form with the explicit non-retroactive-repricing warning | Ch. 3.3, 4.3 |
| **5 — Subscriptions & Payments** | Read-only lists with status filters, client-side user/plan name resolution | Ch. 3.4, 3.5, 4.4, 4.5 |
| **6 — Admin management** | List, create-admin-then-assign-role wizard, active toggle, role assign/revoke, self-modification confirmation | Ch. 2.4, 2.5, 3.6 |
| **7 — Audit log** | Read-only list, scoped correctly per the audit report's §2 finding | Ch. 3.8 |
| **8 — Polish & ship** | Empty/loading/error states throughout, the pre-build checklist re-verified against the finished app, a manual pass through every non-negotiable rule in §2 above | Ch. 5 |

## 5. Definition of done

A phase is done when its screens are wired against a real running `admin-service` (the docker-compose
stack, or a deployed environment) — not just implemented against the documented shapes and assumed
correct. Pay particular attention to the scenarios most likely to be skipped on a first pass:

- A freshly created admin (via the Admin Management screen) genuinely 403s on every page until a role is
  assigned — confirm your create-flow actually chains the two calls, don't just assume it from the code.
- Letting a login session actually sit past `ACCESS_TOKEN_EXPIRE_MINUTES` (or hand-editing a dev token's
  `exp` claim) and confirming the app cleanly redirects to login with no console errors from a phantom
  refresh attempt.
- A plan price edit, followed by checking that the warning copy about non-retroactive AUTO-subscriber
  repricing actually appeared before the admin confirmed the change.
- The Audit Logs screen, checked against a real sequence of admin actions (login, create admin, assign
  role) to confirm it shows exactly those and does not imply it's tracking plan/subscription/payment
  changes.

## 6. When you're done with a phase

Report back with: what's built and verified against a real backend, anything blocked (and why), and
anything you found in the real backend that disagrees with `admin-frontend-integration/` or the audit
report — both were generated from the backend source at a point in time; if the backend has changed since,
the docs need a corresponding update, not a frontend workaround.
