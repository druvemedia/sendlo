# Sendlo — Frontend Team Kickoff Prompt

> Copy everything below this line and hand it to whoever is building a Sendlo client — the Next.js web
> team, the Expo mobile team, a future Flutter/native team, or an AI coding assistant pairing with any
> of them. It's written to be pasted as-is into a kickoff doc, a Jira epic description, or the first
> message of an AI coding session.

---

> **Correction notice**: an earlier version of this prompt (and the handbook it points to) missed two
> real pieces of the backend — a full `payment-service` (Razorpay billing) and an Nginx reverse-proxy
> gateway now fronting every service. Both are fixed throughout the handbook now. If you're resuming
> work started from an older copy of this prompt, re-read
> [Chapter 1](frontend-handbook/01-project-overview.md) and
> [Chapter 5's PAYMENT-SERVICE section](frontend-handbook/05-api-integration-guide.md#payment-service)
> before continuing — do not assume billing is out of scope.
>
> **Second correction notice ("Payment Service 2.0")**: `payment-service` itself has since grown
> substantially — dual renewal modes (`AUTO`/`MANUAL`), an in-app checkout flow for **both** one-time and
> recurring plans (no more hosted-page redirect for subscriptions), `POST /checkout/verify` +
> `GET /checkout/session/{id}` for the post-checkout success/failure screen, `GET /billing/status` /
> `GET /plans/current` for the billing portal, and `POST /subscription/manual-renew` /
> `POST /subscription/change-plan`. The handbook's payment sections and
> [`08-payment-service.md`](frontend-integration/08-payment-service.md) are current as of this notice —
> see [`PAYMENT_SERVICE_V2_AUDIT.md`](PAYMENT_SERVICE_V2_AUDIT.md) for the full audit. If you built
> against the older single-checkout-path model, treat the checkout/billing sections as changed, not just
> extended.

## 1. What you're building

You are building a frontend client for **Sendlo**, an Instagram comment-to-DM automation SaaS with
billing. A creator connects their Instagram Professional account and defines rules like *"if a comment
contains the word `link`, DM the commenter this message and URL,"* and can subscribe to a paid plan via
Razorpay. The backend (five FastAPI microservices — `auth-service`, `instagram-service`,
`automation-service`, `webhook-service`, `payment-service` — plus an Nginx gateway in front of all five
in production) already exists and is fully built. **Your job is the client only** — do not modify
backend code, and do not design around features the backend doesn't have.

**Billing is real, not a placeholder.** Build it as a first-class part of the app
([Chapter 5](frontend-handbook/05-api-integration-guide.md#payment-service),
[Chapter 6 §6.17](frontend-handbook/06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history)),
not a "Coming soon" card. It is also **not currently a gate on anything else** — automation creation
works with or without an active subscription, since automation-service's capability gate doesn't check
subscription status. Don't invent a paywall the backend doesn't enforce.

## 2. Ground truth — read this before writing any code

All backend facts you need are already documented, generated directly from the backend source code
(not from a spec sheet, not from assumptions). Two document sets exist in this repo:

- **`backend/docs/frontend-handbook/`** — **the primary reference.** 22 chapters, numbered
  `01-project-overview.md` through `22-integration-checklist.md`, plus a `README.md` index. Read this
  one front to back before starting, then keep it open as you build each screen.
- **`backend/docs/frontend-integration/`** — an earlier, differently-organized pass over the same
  backend facts (8 files). Useful as a cross-reference if a handbook chapter is ever ambiguous, but the
  handbook is authoritative and more detailed.
- **`backend/docs/architecture.md`** — backend-internal architecture only (for context on *why* things
  work the way they do); not written for frontend consumption.

### Non-negotiable rules

1. **Never invent an endpoint, field, status code, or behavior.** Every real endpoint is documented in
   [`05-api-integration-guide.md`](frontend-handbook/05-api-integration-guide.md). If it's not there,
   it doesn't exist. Do not build a screen/call against something you assume "probably exists" in a
   typical SaaS.
2. **[`18-not-implemented.md`](frontend-handbook/18-not-implemented.md) is the authoritative "do not
   build this yet" list** — notifications, media/file upload, AI features, workspace/team,
   chat/DM inbox, delivery history, admin/roles, outbound webhooks, search, pagination (**billing and
   analytics are no longer on this list — both are real and implemented, see §18.2/§18.3**), and any
   realtime/WebSocket channel. (Billing/subscriptions used to be on this list — it isn't anymore; see
   §1 above and build it for real.) If product/design has mockups for any item still on this list,
   build the screen but **disable it with a "Coming soon" label** per that chapter's placeholder
   strategy — never fake a success response, never silently drop the screen.
3. **If something genuinely isn't covered by the handbook, stop and ask — don't guess.** Flag the gap
   explicitly (which chapter you checked, what's missing) rather than inventing a contract and moving
   on.
4. **Match field names and types exactly** as given in
   [`09-typescript-models.md`](frontend-handbook/09-typescript-models.md) — `snake_case`, exact
   nullability, exact optionality. Don't "clean up" the wire format inside the `api/` layer.
5. **The response envelope is universal**: every endpoint, every service, returns
   `{success, message, data, errors, metadata}`. Unwrap it in exactly one place (see
   [`08-api-layer.md`](frontend-handbook/08-api-layer.md)) — never let raw envelope JSON leak into
   component code.

## 3. Build order

Work through these phases in order — each one depends on the previous one's foundation being solid.
Do not start automation-CRUD screens before the token-refresh mutex in Phase 0 is tested under
concurrency; a bug there silently logs users out everywhere.

| Phase | Deliverable | Primary chapters |
|---|---|---|
| **0 — Foundation** | Folder structure, env config, the full `api/`/`services/` layer (interceptor, single-flight refresh mutex, error normalization), all TypeScript models, React Query client setup | 2, 3, 8, 9, 13 |
| **1 — Authentication** | Registration (OTP-first, dual-identifier) end to end, login (mobile code + Google), account recovery, refresh/rotation/reuse-detection, sessions, login history, logout, email/phone change with step-up code | 4, 5 (auth-service section), 6 (§6.4–6.6, §6.13–6.16), 10, 12 |
| **2 — Instagram connection & Capability Gate** | Connect flow (full redirect, not fetch), OAuth callback page handling all 5 always-200 branches, status polling, accounts list/disconnect, the derived onboarding-step selector and route guard | 4 (§4.11), 5 (instagram-service section), 6 (§6.7–6.8), 7 (§7.4), 14 (§14.2) |
| **3 — Automation CRUD** | Create/list/detail/update/delete, REGEX client validation, optimistic enable/disable toggle, the 409 duplicate-vs-concurrency handling | 5 (automation-service section), 6 (§6.10–6.12), 7 (§7.9), 13 |
| **3a — Billing** | Plans/pricing (`GET /plans` catalog, including synthesized Free/Enterprise entries), checkout (both AUTO and MANUAL renewal modes, both opened via the same in-app Checkout.js widget), `POST /checkout/verify` + `GET /checkout/session/{id}` post-checkout polling, `GET /billing/status` billing-summary, subscription cancel/resume/manual-renew/change-plan, payment & invoice history — real, build it for real, not a placeholder; confirm it neither gates nor is gated by anything else | 1 (§1.6), 5 (PAYMENT-SERVICE section), 6 (§6.17), 9, 13 |
| **3b — Analytics** | Overview KPI row + messaging/engagement/automation/followers/content/conversions tabs, period selector, client-event tracking helper (`POST /analytics/events`, nine allowlisted names only) — real, build it for real, not a placeholder; label it explicitly as hourly-aggregated (not realtime), never call `/platform-analytics/*` from this app | 1 (§1.7), 5 (ANALYTICS-SERVICE section), 6 (§6.20), [integration reference Ch. 9](frontend-integration/09-analytics-service.md), 13 |
| **4 — Polish** | Skeletons, empty states, retry/offline states, reusable component library, accessibility pass | 11, 17, 19 (§19.9) |
| **5 — Not-yet-implemented placeholders** | Any designed-but-unbuildable screens (notifications, media upload, etc. — **not** billing or analytics, see Phase 3a/3b), each disabled + labeled per the Chapter 18 strategy | 18 |
| **6 — Platform-specific wiring** | Secure storage, deep links, Google/Instagram OAuth via system browser, app-resume handling (mobile) — or middleware, SSR/CSR boundaries, token-storage strategy (web) | 15 (Expo) / 16 (Next.js) |
| **7 — Test & ship** | Work through the full testing guide, then both checklists | 20, 21, 22 |

## 4. Platform split

- **Next.js web team**: read Chapter 16 alongside every phase above.
- **Expo mobile team**: read Chapter 15 alongside every phase above.
- **Future Flutter / native iOS / native Android teams**: the `api/`/`types/` layer's *contract*
  (Chapters 5, 8, 9) is the reusable artifact — re-implement it in your platform's idioms against the
  exact same endpoints; do not re-derive the contract from scratch or from a different source.

## 5. Definition of done

A phase is done when every relevant row in
[`22-integration-checklist.md`](frontend-handbook/22-integration-checklist.md) is checked, **and** the
corresponding scenarios in [`20-testing-guide.md`](frontend-handbook/20-testing-guide.md) have actually
been exercised against a running backend (docker-compose stack) — not just implemented and assumed
correct. Pay special attention to the scenarios that are easy to get wrong on the first pass:

- `GET /oauth/callback` always returns HTTP 200, even on failure — verify your error branching with a
  real consent-denial test, not just the success path.
- The refresh-token single-flight mutex must be verified under real concurrency (two tabs / a
  foreground + background call racing), not just read as code.
- `PATCH /automation/{id}`'s `409` has two indistinguishable causes (duplicate keyword vs. concurrent
  edit) — the universal handling is refetch + re-apply, confirm this is actually wired up, not just
  documented.
- `POST /checkout/order`'s client-side Razorpay widget success callback is **not** proof of payment —
  confirm your UI calls `POST /checkout/verify` (signature check only, activates nothing) and then polls
  `GET /checkout/session/{id}` for a terminal `state` (`PAID`/`FAILED`/`EXPIRED`/`CANCELLED`), rather than
  marking the purchase complete the instant the widget closes.

Before calling anything "shipped," walk the full
[`21-production-checklist.md`](frontend-handbook/21-production-checklist.md) once.

## 6. When you're done with a phase

Report back with: which checklist items are checked, which are blocked (and why), and anything you
found in the real backend that disagrees with the handbook — the handbook was generated from the
backend source at a point in time, and if the backend changes, the handbook needs a corresponding
update, not a frontend workaround.
