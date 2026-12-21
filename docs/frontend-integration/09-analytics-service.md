# 9. Analytics Service

> **New chapter.** An earlier pass over this codebase correctly said no analytics/reporting endpoint
> existed anywhere. That is no longer true — a full `analytics-service` now exists. This chapter
> documents it to the same depth [Chapter 8](08-payment-service.md) covers payment-service. Every claim
> below is traceable to `analytics-service/app/**` and `infra/nginx/conf.d/sendlo.conf`.
>
> **Read this before building any chart.** The single most important fact in this chapter: analytics
> data is **daily-aggregated, not realtime**. `period=today` will read back empty/zero until tomorrow's
> first aggregation pass runs. See [Data freshness](#data-freshness) before promising any live-updating
> number to product/design.

## Base path

Two separate route groups on one service, with very different audiences and network exposure:

| Route group | Base path | Who calls it | Exposed via Nginx? |
|---|---|---|---|
| Creator analytics | `/api/v1/analytics` | Web dashboard, mobile app — any authenticated creator | **Yes** — `location /api/v1/analytics` in `infra/nginx/conf.d/sendlo.conf` |
| Platform analytics | `/api/v1/platform-analytics` | The future Admin Panel backend only | **No** — no location block exists for this prefix; reachable only inside the `sendlo-network` Docker network (e.g. `http://analytics-service:8000/api/v1/platform-analytics/...`) |

Dev: `http://localhost:8020/api/v1` (creator routes only reach the outside world through this port in
local dev the same way every other service does — production reaches it exclusively through the Nginx
host, see [Overview §2.3](00-overview.md#23-api-gateway-nginx)). Health check: `GET /analytics/health`
(generic liveness only — not a platform-analytics route).

**Never call `/api/v1/platform-analytics/*` from the web dashboard or mobile app.** It has no
JWT/authorization layer of its own — see [Platform analytics](#platform-analytics-admin-only) below for
why, and why that's safe today.

## Architecture

```mermaid
flowchart LR
    subgraph Producers["Every other service"]
        Auth[auth-service]
        IG[instagram-service]
        Auto[automation-service]
        Hook[webhook-service]
        Pay[payment-service]
    end
    Auth -- user.registered, user.logged_in, auth.security_event --> MQ
    IG -- dm.sent, workflow.*, instagram_account.* --> MQ
    Auto -- automation.matched --> MQ
    Hook -- comment.received, instagram_message.received --> MQ
    Pay -- payment.*, subscription.*, trial.* --> MQ
    MQ[("RabbitMQ\nsendlo.events exchange")]
    MQ --> EC[analytics-event-consumer\nworker]
    EC --> RE[(analytics.raw_events\nimmutable, append-only)]
    RE --> AW[analytics-aggregation-worker\nhourly, recomputes trailing days]
    AW --> DWM[(daily_workspace_metrics)]
    AW --> DPM[(daily_platform_metrics)]
    AW --> DAE[(daily_active_entities)]
    DWM --> CreatorAPI["GET /api/v1/analytics/*"]
    DPM --> PlatformAPI["GET /api/v1/platform-analytics/*\n(internal only)"]
    DAE --> PlatformAPI
    Web[Web dashboard] -- POST /api/v1/analytics/events --> EventsAPI["POST /api/v1/analytics/events"]
    Mobile[Mobile app] -- POST /api/v1/analytics/events --> EventsAPI
    EventsAPI --> RE
    Web -- Authorization: Bearer --> CreatorAPI
    Mobile -- Authorization: Bearer --> CreatorAPI
```

Three things to internalize before reading the endpoint reference:

1. **No API route ever reads `raw_events` directly.** Every `GET` reads one of the three precomputed
   daily aggregate tables. If an event hasn't been through an aggregation pass yet, it is invisible to
   every read endpoint — including the client event you just POSTed (client events are stored in
   `raw_events` for record-keeping but are **never read by any aggregation metric**, see
   [Client event tracking](#client-side-event-tracking) below).
2. **`workspace_id` = `user_id`.** There is no `Workspace` entity anywhere in this backend (same
   precedent as every other service — see [Overview §1](00-overview.md)). Every creator analytics route
   scopes strictly to the caller's own id, taken only from the verified JWT `sub` claim — never from a
   query param or body, so a creator can never view another creator's data by guessing an id.
3. **`channel` is a generic dimension column, not a per-channel table.** Today only `"instagram"`
   appears; a future WhatsApp/Facebook channel will appear in the same responses automatically, with zero
   schema or endpoint change.

## Creator analytics

Base path `/api/v1/analytics`. **Every route requires `Authorization: Bearer <access_token>`** (the
same access token every other service accepts — see
[Authentication](01-authentication.md)); a missing/invalid token returns `401`. There is no separate
analytics-specific scope or permission — any authenticated creator can call every route below for their
own data.

### Shared query parameters (every `GET` route below except `metric-definitions`)

| Param | Type | Default | Notes |
|---|---|---|---|
| `period` | string | `last_7_days` | One of: `today`, `yesterday`, `last_7_days`, `last_30_days`, `this_week`, `last_week`, `this_month`, `last_month`, `custom`. Anything else → `422`. |
| `date_from` | date (`YYYY-MM-DD`) | — | Required (with `date_to`) only when `period=custom`. Ignored for every other period value. |
| `date_to` | date (`YYYY-MM-DD`) | — | Required (with `date_from`) only when `period=custom`. `date_from > date_to` → `422`. |

`period=custom` without both dates → `422`. There is **no `compare` query parameter** — every response
that includes growth automatically compares against the immediately-preceding period of equal length
(see [Time periods & growth](#time-periods--growth) below); the frontend cannot opt out of this per
request.

Date semantics: `date_from`/`date_to` are **inclusive on both ends**, plain calendar dates (no time
component, no explicit UTC/local timezone marker in the query param itself — see
[Date & timezone behavior](#date--timezone-behavior)).

### `GET /overview`
Purpose: the single call for a workspace's dashboard summary card row.

Response `data`:
```json
{
  "messages_sent": { "value": 812, "previous_period": 640, "growth_pct": 26.88 },
  "automation_executions": { "value": 940, "previous_period": 900, "growth_pct": 4.44 },
  "workflow_completions": { "value": 780, "previous_period": 700, "growth_pct": 11.43 },
  "workflow_failures": { "value": 12, "previous_period": 20, "growth_pct": -40.0 },
  "followers_count": { "value": 15420, "previous_period": 15100, "growth_pct": 2.12 },
  "media_count": { "value": 88, "previous_period": 85, "growth_pct": 3.53 },
  "workflow_completion_rate_pct": 98.48
}
```
`messages_sent`/`automation_executions`/`workflow_completions`/`workflow_failures` are **summed** over
the period. `followers_count`/`media_count` are **gauges** — the latest value observed inside the
period, not a sum (see [Metric definitions](#metric-definitions--growth-fields) below for why summing a
gauge would be meaningless). `workflow_completion_rate_pct` is
`completions / (completions + failures) * 100`, rounded to 2 dp, or `null` if there were zero of either
in the period.

Frontend usage: KPI card row (6 tiles) + one derived completion-rate tile.

### `GET /messaging`
Purpose: messages-sent trend + per-account breakdown.

Query params: shared params above, plus **`channel_account_id`** (optional string) — filters to one
Instagram account.

Response `data`:
```json
{
  "messages_sent": { "value": 812, "previous_period": 640, "growth_pct": 26.88 },
  "trend": [
    { "date": "2026-08-05", "value": 110 },
    { "date": "2026-08-06", "value": 132 }
  ],
  "by_channel_account": [
    { "channel_account_id": "17841400...", "value": 500 },
    { "channel_account_id": "17841401...", "value": 312 }
  ]
}
```
`trend` always has exactly one entry per calendar day in `[date_from, date_to]` — days with no activity
are `value: 0`, never omitted, so a chart library never needs to gap-fill. **`by_channel_account` is
always an empty array `[]` when `channel_account_id` is supplied** (you already filtered to one account,
so there's nothing to break down further) — don't treat an empty array here as "no data," check whether
you sent the filter.

Frontend usage: line/bar trend chart + account-breakdown table or per-account tab selector.

### `GET /engagement`
Response `data`:
```json
{
  "automation_executions": { "value": 940, "previous_period": 900, "growth_pct": 4.44 },
  "workflow_completions": { "value": 780, "previous_period": 700, "growth_pct": 11.43 },
  "workflow_failures": { "value": 12, "previous_period": 20, "growth_pct": -40.0 },
  "trend": [ { "date": "2026-08-05", "value": 130 }, ... ]
}
```
`trend` is the daily series for `automation_executions` only — there is no separate trend for
completions/failures on this endpoint (use `GET /automation` below for those two trends specifically).

Frontend usage: 3 KPI tiles + one trend chart.

### `GET /automation`
Response `data`:
```json
{
  "workflow_completions": 780,
  "workflow_failures": 12,
  "completion_rate_pct": 98.48,
  "trend_completions": [ { "date": "2026-08-05", "value": 108 }, ... ],
  "trend_failures": [ { "date": "2026-08-05", "value": 2 }, ... ]
}
```
Note the shape difference from every other endpoint: `workflow_completions`/`workflow_failures` here are
**bare numbers**, not `{value, previous_period, growth_pct}` blocks — this endpoint doesn't report
period-over-period growth for these two fields. `completion_rate_pct` is `null` if there were zero
completions and zero failures in the period.

Frontend usage: two overlaid/stacked trend lines (completions vs. failures) + a completion-rate tile.

### `GET /followers`
Response `data`:
```json
{
  "current_followers": 15420,
  "followers_gained": 320,
  "growth_pct": 2.12,
  "trend": [ { "date": "2026-08-05", "value": 15100 }, ... ],
  "by_channel_account": [ { "channel_account_id": "17841400...", "value": 15420 } ]
}
```
**Growth basis differs from every other endpoint on this page**: `growth_pct`/`followers_gained` compare
the **latest value in the requested period against the earliest value in that same period** — not
against the previous equal-length period the way `overview`/`messaging`/etc. do. `current_followers` is
`null` if there is no `followers_count` data point at all in the range (e.g., no Instagram account
connected, or the range predates the account's connection) — render an empty state, not `0`.

Source data freshness: follower counts update roughly every ~24h, driven by instagram-service's
`profile_refresh_worker` cadence, then folded in on the next hourly aggregation pass — so this number can
lag the real Instagram follower count by up to ~2 aggregation-cycle+refresh-cycle windows. Don't badge it
"live."

Frontend usage: follower-count hero tile + growth trend chart + per-account breakdown if multiple
Instagram accounts are connected.

### `GET /content`
Response `data`:
```json
{
  "automation_executions": 940,
  "workflow_completions": 780,
  "by_channel_account": [ { "channel_account_id": "17841400...", "value": 600 } ]
}
```
**Aggregate totals only.** There is no per-post or per-automation ranking anywhere in this response —
`daily_workspace_metrics` dimensions by `channel`/`channel_account_id` only, not by individual
automation or post. **Do not build a "top-performing post" or "top automation" leaderboard against this
endpoint** — the data to rank individual entities doesn't exist in this first implementation. If product
needs that, it's a backend gap to raise, not something derivable client-side from what's returned here.

Frontend usage: two summary tiles + account breakdown. Not a content-performance table.

### `GET /conversions`
Response `data`:
```json
{
  "automations_triggered": 940,
  "messages_sent": 812,
  "trigger_to_send_rate_pct": 86.38
}
```
**The funnel is intentionally shallow**: `automations_triggered` (a comment matched a rule) →
`messages_sent` (a DM actually went out). There is **no click/button-tap-level conversion step** — the
underlying `WorkflowStepCompletedEvent` does not carry interaction/button-tap details on the wire today.
Do not build a multi-stage funnel chart implying click tracking exists; this endpoint supports exactly
one conversion rate.

Frontend usage: a single two-stage funnel visualization or one conversion-rate tile.

### `GET /automation-summary`
Instagram automation compared with an earlier period, for the Analytics screens: [chapter 16](16-business-analytics.md).

### `GET /metric-definitions`
Returns the same static dictionary [Metric definitions](#metric-definitions--growth-fields) below
describes — **unfiltered**, including definitions for metrics this creator-facing API never actually
returns (`mrr`, `dau`, `wau`, `mau`, etc. — those are platform-only). See that section before building
any UI off this endpoint's response directly.

## Platform analytics (admin-only)

Base path `/api/v1/platform-analytics`. **Has no authentication or authorization dependency at all in
this service's code** — this is a deliberate, reviewed design decision
(`app/api/v1/platform_analytics.py`'s module docstring: *"Analytics should NOT own admin
authorization... the Admin Panel will own administrator authentication, roles, and permissions"*), not
an oversight. The only access control today is network isolation: **these routes have no location block
in `infra/nginx/conf.d/sendlo.conf`**, so they are unreachable from the public internet and reachable
only from another container inside the `sendlo-network` Docker network.

**Consequence for you as a frontend engineer: never call any `/api/v1/platform-analytics/*` route from a
browser or mobile app, under any circumstance, even if you can technically resolve the internal
hostname in a dev environment.** There is nothing in this service stopping you from doing it — the
safety boundary is entirely "the public gateway doesn't route there," and calling it directly from a
client would defeat that boundary and expose every workspace's platform-wide data (revenue, DAU/WAU/MAU
across all creators, etc.) to whoever holds any valid creator session, or to nobody at all, since these
routes require no token.

```
Creator (web/mobile)              Admin (separate, not-yet-shipped frontend)
        |                               |
        v                               v
  /api/v1/analytics/*         admin-service's GET /api/v1/dashboard/*
        |                               |
        v                               v
  analytics-service   <—internal-only—  admin-service (proxies to /platform-analytics/*)
```

> **Update — an `admin-service` now exists in this repository** (in progress, not yet released), and it
> already consumes this exact surface: `admin-service/app/api/v1/dashboard.py` proxies
> `GET /api/v1/dashboard/overview|users|revenue|messaging|channels|growth` straight through to the
> matching `GET /api/v1/platform-analytics/*` route via `AnalyticsServiceClient`, gated by its own
> `require_permission` RBAC check — exactly the architecture described below. `admin-service` calls
> analytics-service with **no service credential/token** (confirmed in
> `admin-service/app/clients/analytics_service_client.py`'s own docstring): it relies entirely on the
> same "not publicly routed" boundary every other internal caller does, since analytics-service
> "doesn't know what an admin is," by design.
>
> **This still changes nothing about today's web/mobile creator-app integration** — `admin-service` has
> its own separate base path/port, its own admin login (`admin-service/app/api/v1/auth.py`), and its own
> RBAC model, entirely disjoint from the creator JWT this chapter's `/api/v1/analytics/*` routes use.
> There is still no Admin Panel **frontend** anywhere in this repository — `admin-service` is a backend
> only. Nothing here changes the rule above: **never call `/api/v1/platform-analytics/*` (or
> `admin-service`'s own routes) from the creator web dashboard or mobile app.**

Routes (all take the same shared query params as creator analytics, minus `channel_account_id`):
`GET /overview`, `GET /users`, `GET /revenue`, `GET /messaging`, `GET /channels`, `GET /growth`,
`GET /metric-definitions`. `get_users` is where `dau`/`wau`/`mau` actually live —
see [DAU / WAU / MAU](#dau--wau--mau) below. `get_revenue` is where `mrr`/`arr`/`arpu`/subscriber/churn
data lives — see [Revenue](#revenue) below. **Neither is available through any creator-facing route.**

## Client-side event tracking

`POST /api/v1/analytics/events` — the one write route creator apps call directly, still JWT-authenticated
(`Authorization: Bearer <access_token>`) and rate-limited **by client IP**, independent of the auth
token, at 120 requests/minute (`CLIENT_EVENT_RATE_LIMIT_PER_MINUTE`), scope `analytics-client-events`.
Exceeding it returns `429`.

Request body:
```json
{
  "events": [
    {
      "event_name": "screen_view",
      "occurred_at": "2026-08-11T09:30:00Z",
      "platform": "web",
      "properties": { "screen": "dashboard" }
    }
  ]
}
```
- `event_name` — **must** be one of the nine allowlisted names below. `occurred_at` — optional, ISO 8601
  datetime; defaults to server-received time if omitted. `platform` — **required**, one of
  `"web" | "ios" | "android"` (no `"macos"`/`"windows"`/other values — reject/normalize client-side to
  one of these three before sending). `properties` — optional free-form object, defaults to `{}`.
- Batch max size: **50 events per request** (`CLIENT_EVENT_BATCH_MAX_SIZE`) — a larger batch returns
  `422` for the entire request, nothing is stored.
- **If any single event in the batch has an unrecognized `event_name`, the entire batch is rejected with
  `422` — none of the events are stored, including the valid ones.** This is deliberate: a typo'd
  integration should fail loudly during development, not silently drop one event while storing the rest.

Response:
```json
{ "accepted": 1, "stored": 1 }
```
`accepted` is always `len(events)` from the request (once past validation). `stored` reflects how many
were actually inserted — in practice this always equals `accepted`, since each event gets a fresh
server-generated id per request; there is **no client-supplied idempotency key** for this endpoint
(unlike, say, payment-service's checkout `Idempotency-Key`). A network retry of the same POST **will**
create duplicate rows. Since these events are explicitly non-business-critical (see below), a rare
duplicate is an acceptable trade — do not build client-side dedup logic to compensate for this; it isn't
worth the complexity for this data.

### The allowlist

Exactly these nine, and no others, are accepted (`app/services/client_event_service.py`,
`ALLOWED_CLIENT_EVENT_NAMES`):

| `event_name` | Suggested use |
|---|---|
| `screen_view` | A screen/page became visible |
| `feature_opened` | A discrete feature/panel was opened (e.g. opening the automation builder) |
| `button_clicked` | A tracked button/CTA was tapped |
| `onboarding_started` | Onboarding flow entered |
| `onboarding_completed` | Onboarding flow finished |
| `settings_changed` | A settings toggle/value was changed |
| `checkout_started` | Checkout/upgrade flow entered (product-usage signal only — **not** how payment-service's own checkout is tracked; see below) |
| `analytics_page_opened` | The analytics dashboard itself was opened |
| `filter_used` | A dashboard/list filter was applied |

There is **no dynamic/extensible event taxonomy** — adding a tenth event name is a backend code change
(`ALLOWED_CLIENT_EVENT_NAMES` in `client_event_service.py`), not a frontend-only decision. If product
wants to track a new interaction, request the name be added server-side first; sending an unlisted name
will always `422`.

### Product events are NOT business metrics — read this before wiring anything up

**Nothing you POST to `/api/v1/analytics/events` ever appears in any `GET /api/v1/analytics/*` or
`GET /api/v1/platform-analytics/*` response.** Client events are stored (tagged
`product_area: "product_usage"`, `source: "client:web"` / `"client:ios"` / `"client:android"`) purely as
a raw, queryable-later product-usage log. The aggregation worker's metric builders
(`_aggregate_workspace_metrics`, `_aggregate_platform_counts`, `_aggregate_activity` in
`app/workers/aggregation_worker.py`) match only backend domain event names (`dm.sent`,
`workflow_step.completed`, `automation.matched`, `workflow.completed`, `subscription.*`, `payment.*`,
...) — none of the nine client event names above ever match, so a client event can **never** move
`messages_sent`, `automation_executions`, `mrr`, DAU, or any other number this service reports.

This is by design, not a gap to work around: business-critical counts must survive an app crash, a
closed browser tab, or an ad blocker the way a client-side `fetch()` cannot. **Do not send a
`button_clicked` for "message sent" and expect it to move the Messages Sent KPI tile — it never will.**
If a number needs to be accurate for billing, dashboards, or growth reporting, it already comes from a
backend domain event; client events exist only to answer "how do people navigate the product," a
strictly separate question.

## Metric definitions & growth fields

`GET /metric-definitions` (both creator and platform variants — **same unfiltered dictionary**, see
`app/services/metric_definitions.py`) returns an entry per metric name:
```ts
interface MetricDefinition {
  name: string;
  description: string;
  formula: string;          // human-readable, not executable — for developer/support reference
  source: string;            // which service/event(s) this is derived from
  dimensions: string[];      // e.g. ["channel", "channel_account_id"]
  aggregation: "count" | "sum" | "gauge" | "ratio" | "distinct_count";
  update_frequency: string;  // e.g. "daily", "~24h (profile_refresh_worker cadence)"
  audience: "admin" | "creator" | "both";
}
```
**`audience` is the field that matters most for you.** It tells you whether a metric is meant for the
creator dashboard, the future Admin Panel, or both — but **the API does not filter the response by
audience**. `GET /api/v1/analytics/metric-definitions` (the creator-facing route) returns definitions for
`mrr`, `dau`, `wau`, `mau`, `new_users`, `arr`, `new_mrr`, `churned_mrr`, `net_new_mrr`, `arpu` — every
one of them `audience: "admin"` — even though **no creator endpoint ever returns a value for any of
them**. Filter this dictionary client-side by `audience !== "admin"` before using it to power any
creator-facing dynamic label/tooltip; otherwise you will build UI copy for numbers the creator dashboard
will never actually receive.

Currently defined metrics (14 total): `dau`, `wau`, `mau`, `new_users`, `mrr`, `arr`, `new_mrr`,
`churned_mrr`, `net_new_mrr`, `arpu` (all `audience: "admin"`) and `messages_sent`,
`automation_executions`, `workflow_completions`, `workflow_failures` (`audience: "both"`) and
`followers_count` (`audience: "creator"`).

### The `{value, previous_period, growth_pct}` block

Most metrics above are returned as this shape:
```ts
interface MetricBlock {
  value: number | null;
  previous_period: number | null;
  growth_pct: number | null;
}
```
`growth_pct` is computed once, centrally (`app/services/growth.py`), identically everywhere it appears:
`round((current - previous) / abs(previous) * 100, 2)`. It is **`null`** — never `0`, never `Infinity` —
whenever `previous` is `null` or `0`. **Render `null` as "New" or "—", never as `0%` or a blank chart
gap** — a `null` here specifically means "no meaningful percentage exists," not "no change." Dividing by
`abs(previous)` (not `previous`) means a sign-flip (e.g. a negative MRR adjustment swinging back positive)
still produces a correctly-signed, sane percentage rather than an inverted one — you don't need to
special-case this client-side.

## Time periods & growth

Every period below is resolved server-side (`app/services/period.py`) from a snapshot of `date.today()`
at request time — there is no frontend-suppliable timezone offset:

| `period` value | Range |
|---|---|
| `today` | `[today, today]` |
| `yesterday` | `[yesterday, yesterday]` |
| `last_7_days` (default) | `[today-6, today]` — 7 days inclusive, ending today |
| `last_30_days` | `[today-29, today]` |
| `this_week` | `[Monday of this week, today]` |
| `last_week` | `[Monday of last week, Sunday of last week]` |
| `this_month` | `[1st of this month, today]` |
| `last_month` | `[1st of last month, last day of last month]` |
| `custom` | `[date_from, date_to]` as supplied — both required, `date_from <= date_to` enforced |

Growth (`previous_period`/`growth_pct` on every metric block) always compares against the **immediately
preceding period of the same length** — e.g. `last_7_days` compares against the 7 days before that,
`this_month`-so-far compares against an equal-length window immediately before the 1st of this month, not
against last calendar month as a whole. There is no way to request a different comparison baseline (no
`compare_to` param); if product wants "vs. same period last year," that is not supported today.

**Exception**: `GET /followers`'s `growth_pct`/`followers_gained` compare earliest-vs-latest **inside**
the requested period, not against a preceding period — see that endpoint's entry above.

## Channel / account dimension

`channel` (`"instagram"` today) and `channel_account_id` (an Instagram account id) are plain dimension
columns on the aggregate tables, not separate per-channel endpoints or tables. What's actually filterable
today, endpoint by endpoint:

- `GET /messaging` — the only creator route that accepts `channel_account_id` as a request filter.
- `GET /followers`, `GET /content` — return a `by_channel_account` breakdown array (all accounts,
  unfiltered) but do **not** accept a `channel_account_id` query param to filter to one.
- `GET /overview`, `GET /engagement`, `GET /automation`, `GET /conversions` — no account
  dimensioning at all; always whole-workspace totals.
- `GET /platform-analytics/channels` (internal/admin only) — the only route that breaks down by
  `channel` (not `channel_account_id`) across the whole platform.

Build an "All accounts" vs. "Account A / Account B / Account C" selector only where the table above says
a filter or breakdown actually exists; don't add a channel-account dropdown to `GET /overview`'s card row
expecting it to do anything server-side. When a second channel type (e.g. WhatsApp) is added in the
future, it will appear as a new `channel` value in the exact same fields — no frontend contract change
required, just a new value to branch icon/label rendering on.

## DAU / WAU / MAU

Available **only** via `GET /platform-analytics/users` (and the `dau`/`wau`/`mau` fields duplicated into
`GET /platform-analytics/overview`) — **never exposed to any creator-facing route.** There is no
per-creator "how active is my team" metric in this backend; DAU/WAU/MAU are platform-wide only.

What they actually count: **distinct `workspace_id`s** (= distinct creator accounts, since
`workspace_id` is `user_id` — see [Overview](00-overview.md)) that logged at least one *qualifying
activity event* on the day(s) in question — **not** literal end-users, sessions, page views, or anything
click-level. A creator's whole team (if this product ever grows multi-seat) would count as one active
workspace, not N active users — because there is no seat/team concept in this backend at all yet
(see the not-implemented chapter).

Qualifying activity is a specific 4-name allowlist, not "any event":
`user.logged_in`, `dm.sent`, `automation.matched`, `workflow.completed`
(`QUALIFYING_ACTIVITY_EVENT_NAMES` in `app/services/event_mapper.py`). A passive inbound webhook
(`comment.received`) or a workflow being *published* (not run) does not count as activity.

**Critically: WAU/MAU are never derived by summing daily DAU counts.** They're computed as
`count(distinct workspace_id)` over a 7-day/30-day trailing window against a dedicated presence table
(`daily_active_entities` — one row per `(day, workspace, activity_type, channel)` observed). 100 DAU on
Monday + 100 DAU on Tuesday is correctly *not* 200 WAU if it's the same 100 workspaces both days. Do not
attempt to reconstruct WAU/MAU client-side from a series of daily numbers — always call `/users` for the
real windowed value.

`mau_growth_pct` compares this period's MAU (trailing-30-days-ending-`date_to`) against the previous
period's MAU (trailing-30-days-ending-the-previous-period's `date_to`) — same centralized growth formula
as everywhere else, `null` on a zero/absent baseline.

## Revenue

Available **only** via `GET /platform-analytics/revenue` (with a subset duplicated into
`.../overview` and `.../growth`) — **never exposed to any creator-facing route.** A creator cannot see
platform MRR/ARR/ARPU, their own subscription's contribution to it, or platform-wide subscriber counts
through analytics-service. (A creator's *own* subscription/plan/payment status is a completely separate,
already-implemented surface — `payment-service`'s `GET /billing/status`, see
[Chapter 8](08-payment-service.md) — not part of analytics-service at all.)

Fields: `mrr`, `arr` (`mrr * 12`), `arpu` (`mrr / paid_subscribers`), `paid_subscribers` — all **gauges**
(point-in-time "as of the period's end" values, compared against the same point-in-time value as of the
*previous* period's end — never summed, unlike a flow metric); `new_mrr` (subscriptions that became
ACTIVE this period, not ACTIVE prior period), `churned_mrr` (the reverse), `net_new_mrr`
(`new_mrr - churned_mrr`) — all **sums** over the period; `payment_success_rate_pct` (`payments_succeeded
/ (succeeded + failed) * 100`).

**Known limitation, not fabricated in this documentation**: `net_new_mrr` does not include
expansion/contraction/reactivated MRR (a plan upgrade/downgrade on an already-active subscription is not
split out from "still active" today) — see `app/workers/aggregation_worker.py`'s module docstring. Don't
promise an expansion-MRR breakdown in any admin UI copy built against this endpoint.

## Data freshness

There is no realtime path anywhere in analytics-service. The full pipeline, end to end:

1. A domain event (e.g. `dm.sent`) is published to RabbitMQ the moment the underlying action happens in
   its owning service.
2. `analytics-event-consumer` (a separate worker process, not the API) ingests it into `raw_events`
   — this step is fast (event-driven, not polled) but still asynchronous; there is no guaranteed
   sub-second bound, and it is never awaited by any user-facing request.
3. `analytics-aggregation-worker` (also separate from the API) runs **once per hour**
   (`AGGREGATION_POLL_INTERVAL_SECONDS`, default 3600s) and recomputes a **trailing 3-day window**
   (`AGGREGATION_LOOKBACK_DAYS`, default 3) **ending yesterday** — today's day is never aggregated,
   because it isn't over yet. Each pass is a full recompute-and-upsert of each day in that window (not an
   incremental add), so a late-arriving or redelivered event still gets folded in correctly on the next
   pass.
4. Only after that pass does a number become visible through any `GET` route.

Concretely:
- **`period=today` will show `0`/empty for every count metric until tomorrow's first aggregation pass**
  — this is expected, not a bug. Do not build a "live today" counter against this API; if product wants
  that, it needs a different, explicitly-realtime data source.
- A number for "yesterday" may lag by up to ~1 hour past midnight (worst case: the event landed just
  before the hourly aggregation worker's most recent pass, so it's already included; best case, it landed
  right after, so it waits for the next pass).
- The 3-day lookback means a correction (e.g., a redelivered/out-of-order event for 2 days ago) can
  silently update an already-displayed historical number on the next hourly pass — don't cache a
  "final" historical value client-side for longer than a session; refetch on next visit rather than
  trusting a long-lived local cache for anything less than ~4 days old.

**Recommended UI treatment**: label the dashboard's freshness explicitly (e.g. "Updated hourly" /
"Data as of `HH:00`") rather than implying live data, and treat `period=today` as a special case your UI
either hides entirely or visibly marks as "today's numbers appear tomorrow," rather than showing a
misleading `0`.

## Date & timezone behavior

`date_from`/`date_to` are plain `YYYY-MM-DD` dates with no timezone component. Day boundaries are
resolved two different ways depending on where in the pipeline you are, which happen to agree in this
deployment but are worth understanding precisely:

- **Period resolution** (`app/services/period.py`, `resolve_period`) uses Python's `date.today()` —
  the analytics-service container's own system clock, not an explicit UTC computation in that code path.
- **Raw event day-bucketing and the aggregation worker's "today"** (`app/workers/aggregation_worker.py`,
  `app/repositories/raw_event_repository.py`) use `datetime.now(timezone.utc)` explicitly.

The analytics-service container (`python:3.13-slim`, no `TZ` environment variable set anywhere in its
Dockerfile or docker-compose entry) defaults to UTC, so in practice both resolve to the same day boundary
today. If this service is ever deployed with an explicit non-UTC container timezone, `period=today`'s
resolved date and the aggregation worker's "yesterday" cutoff could disagree by up to a day — not a
concern in the current deployment, but don't assume the two are contractually guaranteed to match by
code; they happen to match by container default.

**There is no per-request timezone parameter.** A creator in a different timezone than UTC will see
"today"/"this week"/"this month" boundaries drawn at UTC midnight, not their local midnight. If product
needs locale-correct day boundaries, that's a backend change (a `tz` query param plumbed into
`resolve_period`), not something the frontend can correct for by re-bucketing an already-aggregated
response.

## Errors

Every error follows the same envelope every other service uses
(`{success: false, message, data: null, errors, metadata}` — see
[Errors](05-errors-realtime-pagination-uploads.md)). Only what's specific to this service:

| Status | When | Example message |
|---|---|---|
| `401` | Missing/invalid/expired `Authorization: Bearer` token on any creator-analytics or client-event route | Standard auth error, same as every other service |
| `422` | Unknown `period` value; `period=custom` missing `date_from`/`date_to`; `date_from > date_to`; unknown `event_name` in a client-event batch; batch size > 50 | `"Unknown period: 'last_3_months'"`, `"date_from and date_to are required when period=custom"`, `"Unknown client event name(s): ['fake_event']"`, `"Batch size 62 exceeds max of 50"` |
| `429` | Client-event ingestion rate limit exceeded (120 req/min per client IP) | `"Too many requests. Limit is 120 per 60s."` |
| `500` | Unhandled server error | Generic — no analytics-specific 500 cases are deliberately raised anywhere in this service |

There is no `403` anywhere in this service (no role/permission system — see
[Overview §3.6](00-overview.md#36-services-requested-in-the-original-brief-that-do-not-exist-in-this-backend)),
and no `404` on any creator-analytics `GET` — a workspace with zero data in range returns `200` with
zeroed/`null`/empty-array fields, never a 404. **Build every chart/tile's empty state around a
`200` response with zero values, not around catching a 404.**

## Data models

```ts
type Period =
  | "today" | "yesterday" | "last_7_days" | "last_30_days"
  | "this_week" | "last_week" | "this_month" | "last_month" | "custom";

interface MetricBlock {
  value: number | null;
  previous_period: number | null;
  growth_pct: number | null; // null = "New"/"—", never 0
}

interface TrendPoint { date: string; value: number; } // one per calendar day, zero-filled

interface OverviewResponse {
  messages_sent: MetricBlock;
  automation_executions: MetricBlock;
  workflow_completions: MetricBlock;
  workflow_failures: MetricBlock;
  followers_count: MetricBlock;   // gauge — latest-in-period, not summed
  media_count: MetricBlock;       // gauge
  workflow_completion_rate_pct: number | null;
}

interface MessagingResponse {
  messages_sent: MetricBlock;
  trend: TrendPoint[];
  by_channel_account: { channel_account_id: string; value: number }[]; // [] when filtered to one account
}

interface EngagementResponse {
  automation_executions: MetricBlock;
  workflow_completions: MetricBlock;
  workflow_failures: MetricBlock;
  trend: TrendPoint[]; // automation_executions only
}

interface AutomationResponse {
  workflow_completions: number; // bare number, NOT a MetricBlock on this endpoint
  workflow_failures: number;
  completion_rate_pct: number | null;
  trend_completions: TrendPoint[];
  trend_failures: TrendPoint[];
}

interface FollowersResponse {
  current_followers: number | null;
  followers_gained: number | null;
  growth_pct: number | null; // earliest-vs-latest IN period, not vs. previous period
  trend: TrendPoint[];
  by_channel_account: { channel_account_id: string; value: number }[];
}

interface ContentResponse {
  automation_executions: number;
  workflow_completions: number;
  by_channel_account: { channel_account_id: string; value: number }[]; // aggregate only, no per-post rank
}

interface ConversionsResponse {
  automations_triggered: number;
  messages_sent: number;
  trigger_to_send_rate_pct: number | null;
}

interface MetricDefinition {
  name: string; description: string; formula: string; source: string;
  dimensions: string[];
  aggregation: "count" | "sum" | "gauge" | "ratio" | "distinct_count";
  update_frequency: string;
  audience: "admin" | "creator" | "both"; // filter client-side before rendering creator UI
}
type MetricDefinitions = Record<string, MetricDefinition>;

// POST /api/v1/analytics/events
type ClientEventName =
  | "screen_view" | "feature_opened" | "button_clicked"
  | "onboarding_started" | "onboarding_completed" | "settings_changed"
  | "checkout_started" | "analytics_page_opened" | "filter_used";

interface ClientEventIn {
  event_name: ClientEventName;
  occurred_at?: string;              // ISO 8601, defaults server-side to receipt time
  platform: "web" | "ios" | "android";
  properties?: Record<string, unknown>;
}
interface ClientEventBatchIn { events: ClientEventIn[]; } // max 50
interface ClientEventBatchResponse { accepted: number; stored: number; }

// Platform analytics (internal/Admin Panel only — never called from web/mobile)
interface PlatformUsersResponse {
  dau: number; wau: number; mau: number;
  mau_growth_pct: number | null;
  new_users: MetricBlock;
}
interface PlatformRevenueResponse {
  mrr: MetricBlock; arr: MetricBlock; arpu: MetricBlock; paid_subscribers: MetricBlock;
  new_mrr: MetricBlock; churned_mrr: MetricBlock; net_new_mrr: MetricBlock;
  payment_success_rate_pct: number | null;
}
interface PlatformChannelsResponse {
  channels: { channel: string; messages_sent: number; automation_executions: number }[];
}
```

## Database schema

Backend-facing, included for completeness — not needed to integrate, but explains why the response
shapes above are what they are. All tables live in the `analytics` Postgres schema.

```mermaid
erDiagram
    raw_events {
        uuid id PK
        string event_id UK "source event's own id — idempotency key"
        string event_name
        int event_version
        timestamptz occurred_at
        timestamptz ingested_at
        string actor_type "USER | SYSTEM"
        string actor_id "nullable"
        string workspace_id "nullable — no owner resolvable for some webhook-service events"
        string product_area "e.g. messaging, billing, product_usage"
        string channel "nullable, e.g. instagram"
        string channel_account_id "nullable"
        string source "producing service, or client:web/ios/android"
        jsonb properties "full event payload, verbatim"
    }
    daily_workspace_metrics {
        uuid id PK
        string workspace_id
        date metric_date
        string metric_name
        string channel "NOT NULL, empty string = no channel"
        string channel_account_id "NOT NULL, empty string = none"
        numeric value
        jsonb dimensions
    }
    daily_platform_metrics {
        uuid id PK
        date metric_date
        string metric_name
        string channel "NOT NULL, empty string = none"
        numeric value
        jsonb dimensions
    }
    daily_active_entities {
        uuid id PK
        date activity_date
        string workspace_id
        string activity_type "one of the 4 qualifying event names"
        string channel "NOT NULL, empty string = none"
    }
```

`raw_events` is immutable/append-only by convention — nothing ever `UPDATE`s a row; a future schema
change to an event type is expressed as a new `event_version`, never a rewrite of old rows.
`daily_workspace_metrics`/`daily_platform_metrics` are upserted **by full recompute** each aggregation
pass (never incrementally added to), keyed by their full dimension tuple, so a redelivered/corrected
event is always safe to fold in on the next hourly pass. `daily_active_entities` is the one table that's
fully deleted-and-reinserted per day on each pass (see the model's own docstring for why a nullable
`channel` would silently defeat its uniqueness guarantee).

## Key facts a frontend engineer must not miss

1. **Not realtime — hourly aggregation, `today` is always empty.** See
   [Data freshness](#data-freshness). This is the single most common source of "why is my new dashboard
   showing zeros" confusion; check the aggregation-worker cadence before filing it as a bug.
2. **DAU/WAU/MAU and all revenue metrics (MRR/ARR/ARPU/subscriber counts) are platform-only.** No
   creator-facing route returns any of them, ever — see [DAU/WAU/MAU](#dau--wau--mau) and
   [Revenue](#revenue). `GET /analytics/metric-definitions` will still describe them (unfiltered), so
   filter by `audience` before using that response to drive UI.
3. **`/platform-analytics/*` has no auth of its own and is not reachable through the public gateway.**
   Never call it from a browser or app — see [Platform analytics](#platform-analytics-admin-only).
4. **Client-side events (`POST /analytics/events`) never move any KPI number.** They're a separate,
   allowlisted, non-business-critical product-usage log — see
   [Client-side event tracking](#client-side-event-tracking).
5. **No per-post/per-automation ranking exists** — `content`'s `by_channel_account` is the finest
   dimension available; there is no "top 10 posts" or "best-performing automation" data source today.
6. **Only `messaging` accepts a `channel_account_id` filter** on the creator side; `followers`/`content`
   return an unfiltered per-account breakdown instead — see [Channel / account dimension](#channel--account-dimension).
7. **`followers`'s growth math is earliest-vs-latest inside the period, every other endpoint's growth is
   vs. the preceding period** — don't reuse one growth-rendering helper's assumptions for both without
   checking which endpoint you're rendering.
