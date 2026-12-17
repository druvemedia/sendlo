# Sendlo Admin Panel — Frontend Kickoff Prompt

> **2026-12-15: superseded on sign-in.** The admin API now signs admins in with a code sent to their mobile number.
> Everything below about login screens, forgot/reset password and forced password resets no longer matches the API; use
> [Admin authentication](admin-frontend-integration/01-overview-and-auth.md) instead.
> **Migrated:** Sendlo backend, website and mobile application.
> **Not migrated and explicitly excluded:** Admin panel frontend and separate PHP landing-page CMS.

> Copy everything below this line and hand it to whoever is building the Admin Panel frontend — a
> dedicated web team, or an AI coding assistant pairing with one. It's written to be pasted as-is into a
> kickoff doc, a Jira epic description, or the first message of an AI coding session. It is the Admin
> Panel's counterpart to [`FRONTEND_TEAM_KICKOFF_PROMPT.md`](FRONTEND_TEAM_KICKOFF_PROMPT.md) (the
> creator-facing app's kickoff prompt) — **do not reuse that prompt or its codebase for this.** These are
> two separate applications with two separate JWT trust domains.

---

## 1. What you're building

You are building the **Admin Panel** — an internal, browser-only web dashboard for Sendlo platform
operators (not creators) to: view platform-wide analytics, look up and manage creator accounts (profile
edits, suspend/reactivate, soft-delete/restore), author and edit pricing plans (including duplicate/
archive/restore/delete), view and manage subscriptions and payments across every user (including manual
plan assignment, entitlement overrides, and cancel+refund), maintain the feature catalog, manage other
admin accounts and their roles, and review the admin action log. This is a separate application from the
creator-facing Sendlo app — separate login, separate JWT trust domain, separate backend service
(`admin-service`), no shared codebase, no shared token storage.

**The backend already exists and is fully built — and has grown substantially since this prompt was first
written.** `admin-service` (a FastAPI service) plus the admin-scoped `/api/v1/internal/*` routes it calls
in `auth-service`/`payment-service`/`usage-service`, and `analytics-service`'s `/platform-analytics/*`,
are all live, tested, and documented. **Your job is the client only** — do not modify backend code, and do
not design around features the backend doesn't have. Current surface: **18 permission codes**, 6 fixed
roles, roughly 45 endpoints across auth/dashboard/users (including lifecycle mutations and entitlement
overrides)/plans (including lifecycle mutations)/subscriptions (including cancel+refund)/payments/
features/admins/roles/audit-logs/usage. **Do not trust an "roughly N permission codes/endpoints" figure
you find elsewhere in this repo without checking the date/revision-notice on it — this count has already
been revised twice; always defer to [`02-rbac-and-permissions.md`](admin-frontend-integration/02-rbac-and-permissions.md)'s
live table over any prose summary, including this one.**
Read the docs below before assuming anything is missing — a few "obvious admin panel features" (permanent
user ban, custom roles, a standalone refund-any-payment action) are still **deliberately not built**; see
§2's non-negotiable rule 2 for the current list.

There is no mobile counterpart to build — web only.

## 2. Ground truth — read this before writing any code

All backend facts you need are already documented, generated directly from reading the backend source (not
from a spec sheet, not from assumptions):

- **[`docs/admin-frontend-integration/`](admin-frontend-integration/README.md)** — **the primary
  reference.** 5 chapters plus a README index: overview/auth, RBAC/permissions, the full API reference
  (now including user lifecycle, plan lifecycle, the feature catalog, and subscription cancel+refund —
  all added after this prompt's first version), TypeScript data models, and a screens/errors/checklist
  chapter. Read this front to back before starting, then keep it open as you build each screen.
- **[`docs/ADMIN_BACKEND_AUDIT_REPORT.md`](ADMIN_BACKEND_AUDIT_REPORT.md)** — a code-grounded audit of real
  gaps and non-obvious behaviors. Read its revision notice first: an earlier pass flagged "no refresh
  flow" and "no plan-audit trail" as the two headline gaps — both are now fixed by a backend hardening
  pass, replaced by more specific behaviors (refresh-token reuse detection, a bounded post-logout token
  window, two separate audit records per plan mutation, last-Super-Admin protection). **Read this before
  designing the auth layer or the Audit Logs screen** — the *current* backend behavior is more subtle than
  "just build a normal login," and building against stale assumptions (either "no refresh at all" or "a
  fully generic refresh flow with no reuse-detection edge cases") will produce a UI that either can't do
  what the backend supports or breaks the first time an admin has two tabs open.

### Non-negotiable rules

1. **Never invent an endpoint, field, status code, or behavior.** Every real endpoint is documented in
   [`03-api-reference.md`](admin-frontend-integration/03-api-reference.md). If it's not there, it doesn't
   exist. This backend is small enough that "probably also has X" is almost always wrong — check first.
2. **Do not build screens/actions for anything confirmed out of scope**: a permanent/irreversible user
   "ban" (only suspend and soft-delete-with-restore exist), a standalone "refund any payment" action
   independent of subscription cancellation (refund only exists bundled into `POST
   /subscriptions/{id}/cancel`), custom role creation or permission editing, any cross-service audit view
   beyond admin-service's own identity actions. **User suspend/edit and subscription cancel/refund are
   now real — do not skip building them** on the assumption they're still out of scope; an earlier
   version of this list was wrong about both. See the audit report §7 for the current confirmed list,
   cited directly from backend docstrings, not inferred.
3. **Auth is a real short-lived-access + rotating-refresh-token model with reuse detection** — build a
   proper single-flight refresh mutex, tested under actual concurrency (two tabs, or two parallel requests
   racing an expiry), not a naive "retry once" that can double-fire and force a spurious logout. See
   [Chapter 1.4–1.5](admin-frontend-integration/01-overview-and-auth.md#14-the-token-model--short-lived-access-token-rotating-refresh-token).
   Don't port Sendlo's creator-facing frontend's *token storage/trust domain* here (Chapter 1.3 — separate
   secrets, separate storage key, no shared codebase) — but the *shape* of its refresh-mutex logic is the
   right pattern to reuse conceptually, since both backends now implement the same rotation-with-reuse-
   detection design independently.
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

## 3. Stack

**React + Vite (SPA), confirmed** — no SSR/routing-layer auth complexity worth taking on for an
internal, always-authenticated tool whose entire session model (access+refresh token pair, held
client-side) is a plain client-side concern (Chapter 1.4), and no shared toolchain constraint pulling this
toward Next.js. Use whatever project already exists rather than re-scaffolding. Regardless of scaffold
specifics:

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
| **1 — Auth** | Login screen, token storage, the refresh mutex + 401→refresh→retry→(redirect-to-login on refresh failure) flow, logout, forgot/reset-password screens, the bootstrap screen (likely ops-only, not main nav) | Ch. 1 in full |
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
- Letting an access token actually expire (or hand-editing a dev token's `exp` claim) mid-session and
  confirming the app transparently refreshes and retries — no visible flicker, no lost form input, no
  duplicate requests — rather than dropping the admin to `/login`.
- Two tabs (or two parallel requests) racing an expired access token at the same time, confirming exactly
  one `POST /auth/refresh` fires and both callers succeed off the same result — then separately confirming
  that presenting an already-used refresh token deliberately produces a real, clean logout (not a crash or
  an infinite retry loop).
- A Super-Admin-forced password reset against a test admin, confirming that admin's next login attempt with
  their old password gets the distinct "reset required" message (not a generic wrong-password error), and
  that their existing session is actually dead.
- A plan price edit, followed by checking that the warning copy about non-retroactive AUTO-subscriber
  repricing actually appeared before the admin confirmed the change, and then checking the Audit Logs
  screen shows a `plan.update` entry for it.
- The Audit Logs screen, checked against a real sequence of admin actions (login, create admin, assign
  role, a plan edit) to confirm it shows exactly the documented action set (Chapter 3.8) and does not imply
  it's tracking payment-service's own before/after plan-state record.

## 6. When you're done with a phase

Report back with: what's built and verified against a real backend, anything blocked (and why), and
anything you found in the real backend that disagrees with `admin-frontend-integration/` or the audit
report — both were generated from the backend source at a point in time; if the backend has changed since,
the docs need a corresponding update, not a frontend workaround.
