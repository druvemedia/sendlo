# 10. Usage & Plan Limits

> **New chapter.** A full `usage-service` now exists in this repository, plus plan-limit enforcement
> wired into `instagram-service` and `automation-service`. None of this existed anywhere in an earlier
> pass over this codebase. Every claim below is traceable to `usage-service/app/**`,
> `shared-lib/sendlo_shared/usage/**`, and the specific enforcement call sites named throughout.

## What this is, in one paragraph

Every paid plan (`Plan.limits` in payment-service) caps a fixed set of numeric metrics — how many
Instagram accounts a creator can connect, how many automations/templates/workflows they can have, how
many messages they can send per month. **This system enforces those caps and lets a creator see their
own consumption** — it does not change plan pricing/features (that's payment-service, see
[Chapter 8](08-payment-service.md)) and it is not the same thing as analytics (Chapter 9's metrics
describe *what happened*; this chapter's metrics describe *how much of your plan you've used*).

## Two kinds of limit — read this before building any usage UI

The nine metrics in the platform's registry split into two structurally different kinds. **Only one kind
is ever readable via an API** — this is the single most important fact in this chapter.

| Kind | Metrics | Resets? | Enforced how | Readable via API? |
|---|---|---|---|---|
| **Resource** (point-in-time count) | `accounts`, `automations`, `workflow_steps`, `message_templates`, `active_workflows` | Never — it's "how many exist right now" | A live `COUNT(*)` in the owning service at creation time | **No** — derive it client-side from the list endpoint you already call (`GET /accounts`, `GET /automation`, `GET /message-templates`) and compare its length to the plan's `limits.<key>` from `GET /plans/current` (payment-service) |
| **Usage** (billing-period flow) | `monthly_messages`, `monthly_dm`, `monthly_comments`, `automation_runs` | Every UTC calendar month | An atomic Redis gate (`sendlo_shared.usage.check_and_consume`), called synchronously by the service performing the action, *before* it happens | **Yes** — `GET /api/v1/usage` / `GET /api/v1/usage/{metric}` (this chapter) |

`GET /api/v1/usage` **only ever returns the four "usage" metrics** — `usage-service` filters resource
metrics out of its own response entirely (`UsageQueryService` skips any `MetricDefinition` whose
`type != "usage"`). Do not expect `accounts`/`automations`/`workflow_steps`/`message_templates`/
`active_workflows` to appear in this response, ever — there is no endpoint anywhere that returns "3 of 5
automations used" as a number; you already have everything needed to compute it yourself from
`GET /automation`'s array length plus `GET /plans/current`'s `limits.automations`.

## Base path

`/api/v1/usage` on `usage-service`. **No direct host port mapping exists in local dev** (unlike
auth/instagram/automation/payment/analytics) — reach it through the Nginx gateway
(`/api/v1/usage/...`) even in local development, same as production. Health check: `GET /usage/health`.

Every route requires `Authorization: Bearer <access_token>`, scoped to the caller's own data only (no
`user_id` param anywhere — always the verified JWT). There is no `/api/v1/internal/*` public route
(admin-service-only, gated by a shared service credential, same internal-network-only pattern as
analytics-service's `/platform-analytics/*` — see [Chapter 9](09-analytics-service.md#platform-analytics-admin-only)).
Never call it from the creator app.

## Endpoints

### `GET /usage`

| | |
|---|---|
| **Purpose** | Every "usage"-type metric's state for the caller's current billing period, in one call |
| **Auth** | Required |

**Success (200)**:
```json
{
  "success": true, "message": "Success",
  "data": [
    { "metric": "monthly_messages", "label": "Messages (Total)", "unit": "messages",
      "used": 812, "limit": 1000, "remaining": 188,
      "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" },
    { "metric": "monthly_dm", "label": "Direct Messages", "unit": "messages",
      "used": 640, "limit": 1000, "remaining": 360,
      "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" },
    { "metric": "monthly_comments", "label": "Public Replies", "unit": "messages",
      "used": 172, "limit": 1000, "remaining": 828,
      "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" },
    { "metric": "automation_runs", "label": "Automation Runs", "unit": "runs",
      "used": 940, "limit": -1, "remaining": -1,
      "period_start": "2026-08-01T00:00:00Z", "period_end": "2026-09-01T00:00:00Z" }
  ],
  "errors": [], "metadata": null
}
```
Always exactly these four metrics, always in `METRIC_REGISTRY` order. A brand-new user or one with zero
activity this month still gets `used: 0` for every metric (never a 404, never an empty array) — this is
a normal, always-populated response.

**`limit`/`remaining` are `-1` for an unlimited plan — never `null`.** Render `-1` as "Unlimited," not as
a literal `-1` or a blank. `remaining` is pre-computed server-side as `max(limit - used, 0)` (floored at
zero, so it's never negative even if `used` momentarily exceeds `limit` due to the timing note below) —
don't recompute it yourself from `limit`/`used`.

`monthly_dm` and `monthly_comments` are **sub-breakdowns of `monthly_messages`**, not independent totals
— sending one DM increments both `monthly_dm` and `monthly_messages` together (see
[Sub-metric pooling](#sub-metric-pooling-monthly_dm--monthly_comments--monthly_messages) below). A
dashboard showing all three should make this relationship visually obvious (e.g. `monthly_messages` as
the primary bar, `monthly_dm`/`monthly_comments` as a stacked breakdown inside it) — don't present them
as three unrelated, independently-capped counters.

### `GET /usage/{metric}`

| | |
|---|---|
| **Purpose** | One metric's state — identical shape to one entry of `GET /usage`'s array |
| **Auth** | Required |
| **Params (path)** | `metric: string` — one of `monthly_messages`, `monthly_dm`, `monthly_comments`, `automation_runs` |

**Success (200)**: one `UsageMetricSummary` object (not wrapped in an array). **Errors**: `404` for any
`metric` value not in the four above — **including a valid resource-metric name like `"automations"`**.
`GET /usage/automations` is a `404`, not "the count of automations" — resource metrics simply aren't
queryable through this service at all, under any path.

## Sub-metric pooling: `monthly_dm` + `monthly_comments` → `monthly_messages`

A single DM send atomically reserves against **both** `monthly_dm` and `monthly_messages` in one Redis
call — if either would be exceeded, neither is incremented and the send is blocked (same for a public
reply against `monthly_comments` + `monthly_messages`). Two consequences worth designing around:

1. **A creator can hit `monthly_messages` (the shared pool) before hitting `monthly_dm` or
   `monthly_comments` individually.** E.g. a plan with `monthly_messages: 1000, monthly_dm: 1000,
   monthly_comments: 1000` still only allows 1000 total sends across both channels combined — sending
   700 DMs and then attempting a 301st public reply fails on the `monthly_messages` pool at 1000, not on
   `monthly_comments` (which is still only at 300). Surface **which** metric was actually hit — see the
   error shape below — rather than assuming "the one the user was doing" is always the blocking one.
2. **A failed send releases its reservation.** If the Meta API call itself fails after the gate already
   incremented the counter, the responsible executor calls the compensating `release()` — a rejected/
   timed-out send never permanently costs quota. This means `GET /usage`'s numbers can occasionally drop
   between two polls (a pending send that gets released) — don't build a UI that asserts usage counters
   only ever increase within a period; treat every `GET /usage` response as the current truth, not a
   monotonic sequence.

## When a limit is hit — the exact error shape (read this before building an upgrade prompt)

`enforce_resource_limit`/`check_and_consume`'s failure both raise the same
`UsageLimitExceededException` — **`403`, with an error shape that does NOT follow this handbook's usual
"check `errors[0].code`" rule** (see [Chapter 10 §10.1](../frontend-handbook/10-error-handling.md#101-the-three-error-shapes)
in the companion handbook). Actual response body:

```json
{
  "success": false,
  "message": "Plan limit reached for automations (3/3)",
  "data": null,
  "errors": [
    { "field": "automations", "message": "limit_exceeded", "limit": 3, "current": 3 }
  ],
  "metadata": null
}
```

**There is no `errors[0].code` field on this error at all** — `UsageLimitExceededException` always
supplies its own non-empty `errors` array (`{field, message: "limit_exceeded", limit, current}`), which
is used verbatim by every service's shared exception handler, so the handler's usual `code` fallback
never fires. **Detect this error by `response.status === 403 && errors[0]?.message === "limit_exceeded"`
— not by looking for a `USAGE_LIMIT_EXCEEDED` code string anywhere in the JSON body**, even though that
string exists as the exception class's `error_code` attribute server-side; it is never actually
serialized into the response. `errors[0].field` tells you which metric was hit (one of the nine
registry keys above); `errors[0].limit`/`errors[0].current` are the exact numbers to put in an upgrade
prompt without a second `GET /usage` round trip.

```ts
interface UsageLimitError {
  field: string;      // the metric key, e.g. "automations" or "monthly_messages"
  message: "limit_exceeded";
  limit: number;
  current: number;
}
function isUsageLimitError(error: ApiError): error is ApiError & { errors: [UsageLimitError] } {
  return error.status === 403 && error.errors?.[0]?.message === "limit_exceeded";
}
```

### Where you'll actually receive this error

| Endpoint | Service | Metric | Response shape |
|---|---|---|---|
| `POST /automation` | automation-service | `automations` | Normal `403` JSON body, exactly as shown above |
| `POST /message-templates` | automation-service | `message_templates` | Normal `403` JSON body |
| `POST /automation/{id}/workflow` (publish) | automation-service | `workflow_steps` (per-workflow step count) **or** `active_workflows` (only when activating a brand-new workflow, not on republishing an already-active one) | Normal `403` JSON body |
| `GET /oauth/callback` (i.e. connecting past the `accounts` limit) | instagram-service | `accounts` | **Not JSON** — this route always redirects (see [Chapter 9's Instagram section... wait, see the main API reference's `GET /oauth/callback`](02-api-reference.md#get-oauthcallback)). A limit hit here redirects with **`?instagram=failed&reason=account_limit_reached`** — a dedicated reason distinct from every other OAuth failure. You never see the JSON error shape above for this specific case; branch on `reason` instead. |

### Where a limit is enforced but you will **never** see any live error at all

`monthly_dm`, `monthly_comments`, and `automation_runs` are gated **inside asynchronous background
workers** (instagram-service's `SendDMExecutor`/`PublicReplyExecutor`, automation-service's
`comment_consumer`) — not inside any request your frontend makes. A comment arrives on Instagram, gets
matched, and the gate check happens entirely server-side and asynchronously; if it's blocked, that
automation simply doesn't fire. **No API call your app makes will ever 403 for these three metrics** —
there is no live moment to catch. The only way a creator finds out they've hit `monthly_dm`/
`monthly_comments`/`automation_runs` is by noticing their automations have silently stopped
responding, or by you proactively surfacing `GET /usage`'s numbers before that happens.

**Design implication**: poll or fetch `GET /usage` on the dashboard and any automation-related screen,
and show a warning banner well before `remaining` hits zero (e.g. at 90% used) for these three metrics
specifically — this is not optional polish, it's the *only* way a creator learns about this failure mode
short of silently wondering why their automations stopped working.

## Usage period semantics

Every "usage" metric resets on a **UTC calendar month boundary** (`period_start` = the 1st of the month
at `00:00:00Z`, `period_end` = the 1st of the following month) — for every user, regardless of plan or
the user's own subscription billing-cycle date. This is deliberate: it is **not** anchored to
`Subscription.current_period_start`/`current_period_end` (what a "renews on" UI element shows instead —
see payment-service's `GET /billing/status`). Concretely:

- A yearly-billed plan's `monthly_messages` limit still resets every calendar month, not once a year.
- An immediate plan upgrade/downgrade never resets usage counters mid-month — consumption carries over
  within the same calendar month regardless of any subscription change.
- A downgrade takes effect against the **already-accumulated** count for the rest of the current month,
  using the new (lower) limit — not a fresh count.

Don't build a "resets on `next_billing`" countdown using payment-service's subscription date for usage
limits specifically — use `period_end` from `GET /usage` itself, which is always the 1st of next month.

## Data models

```ts
interface UsageMetricSummary {
  metric: "monthly_messages" | "monthly_dm" | "monthly_comments" | "automation_runs";
  label: string;               // human-readable, e.g. "Direct Messages" — safe to render directly
  unit: string;                // e.g. "messages", "runs"
  used: number;
  limit: number;                // -1 = unlimited
  remaining: number;            // -1 = unlimited; otherwise max(limit - used, 0)
  period_start: string;         // ISO 8601 — always the 1st of the current UTC month
  period_end: string;           // ISO 8601 — always the 1st of next UTC month
}
type UsageSummaryResponse = UsageMetricSummary[]; // GET /usage — always exactly 4 entries
// GET /usage/{metric} returns one UsageMetricSummary directly (not wrapped in an array)

interface UsageLimitErrorDetail {
  field: string;                // the metric key that was hit — one of the 9 registry keys
  message: "limit_exceeded";
  limit: number;
  current: number;
}
```

## Resource metrics — not queryable, compute them yourself

For the five resource metrics (`accounts`, `automations`, `workflow_steps`, `message_templates`,
`active_workflows`), there is no summary endpoint anywhere. Build your own "X of Y used" indicator from
data you already fetch:

| Metric | Current count from | Limit from |
|---|---|---|
| `accounts` | `GET /accounts` (instagram-service), filter `connected: true`, take `.length` | `GET /plans/current` (payment-service) → `limits.accounts` |
| `automations` | `GET /automation` (automation-service), `.length` | `limits.automations` |
| `message_templates` | `GET /message-templates` (automation-service), `.length` | `limits.message_templates` |
| `active_workflows` | Not directly listable today — automation-service has no "count my active workflows across all automations" endpoint; this is a genuine gap (see [Chapter 18's not-implemented list](../frontend-handbook/18-not-implemented.md) in the companion handbook) if you need to show this specific one proactively, rather than only reactively via the `403` you'd get on the next workflow activation | `limits.active_workflows` |
| `workflow_steps` | Per-workflow, not account-wide — the step count of whatever workflow you're currently editing in the builder | `limits.workflow_steps` |

`limits` (all five resource keys plus the four usage keys, all in one object) comes from
`GET /plans/current`'s `limits` field — see [Chapter 8](08-payment-service.md#get-planscurrent). This is
the single source of truth for every numeric cap in the product; `usage-service` never duplicates or
re-exposes plan limits, only consumption against them.

## Key facts a frontend engineer must not miss

1. **Only 4 of the 9 plan-limit metrics are ever readable via any API** (`monthly_messages`,
   `monthly_dm`, `monthly_comments`, `automation_runs`). The other 5 (resource counts) must be derived
   from list-endpoint lengths + `GET /plans/current`'s `limits`.
2. **The `403` usage-limit error has no `errors[0].code`** — detect it via
   `errors[0].message === "limit_exceeded"` instead. This is the one exception to this handbook's
   general "check `error.code` first" error-handling rule.
3. **`monthly_dm`/`monthly_comments` share the `monthly_messages` pool** — a creator can be blocked by
   the shared total even with headroom on the specific sub-metric they were using.
4. **Three of the nine metrics never produce a live, catchable error** (`monthly_dm`,
   `monthly_comments`, `automation_runs`) — they're enforced inside background workers. Surface
   `GET /usage` proactively; don't rely on ever seeing a 403 for these three.
5. **Connecting past the `accounts` limit surfaces through the OAuth redirect's `reason` param**
   (`account_limit_reached`), not through this chapter's JSON error shape at all.
6. **Usage periods are always UTC calendar months**, independent of the creator's own subscription
   billing-cycle date.
