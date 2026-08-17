# Super Admin Control Plane — Analytics & Revenue/Usage Metric Reference

Per `docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` Part F: every dashboard metric's exact
definition, source, freshness, currency, timezone, and (where relevant) completeness semantics — so no
future reader has to reverse-engineer a number from code. This is the authoritative reference; if this
document and the code ever disagree, the code is correct and this document is stale and should be fixed.

## Freshness tiers

Every metric below is one of three tiers (established in the plan's Part G2, applied concretely in Part
J3):

- **LIVE** — a direct SQL query against the owning service's own database, computed at request time.
  Always accurate as of `now()`. Used where exact reconciliation matters (revenue figures, current-moment
  counts) and query volume is bounded to admin-dashboard load.
- **AGGREGATED** — served from a precomputed daily rollup table, refreshed on a fixed schedule (currently
  hourly, see below). Used for trend/growth charts where a small propagation delay is acceptable in
  exchange for cheap repeated reads over long date ranges.
- There is no "NEAR-REAL-TIME" tier in the current implementation — the plan's three-tier model reserved
  the name, but every metric shipped so far is cleanly LIVE or AGGREGATED.

## Global conventions

- **Timezone**: every `date_from`/`date_to` range across every endpoint below is interpreted as **UTC
  calendar-day boundaries** (`date_from 00:00:00 UTC` through `date_to 23:59:59.999999 UTC`), resolved via
  `sendlo_shared.period.resolve_period()` — the single shared implementation used by analytics-service,
  payment-service, and usage-service (promoted from analytics-service-only in the Super Admin Control
  Plane project, Part J5; see that module's docstring). AGGREGATED-tier metrics never include "today" — the
  aggregation worker only ever processes full, already-elapsed UTC days.
- **Currency**: the entire platform is single-currency **INR**. Every monetary figure is an integer in
  **paise** (1/100 rupee), matching `payment.payments.amount`'s own unit — no endpoint performs currency
  conversion, and every revenue response echoes an explicit `currency: "INR"` field rather than leaving it
  implicit.
- **Access**: every metric here is reachable only via `/api/v1/admin/*` routes, gated by admin-service's
  RBAC permission system — see `docs/SUPER_ADMIN_RBAC.md` for the permission catalog.

---

## Revenue metrics (LIVE tier — Part J3)

Source of truth: `payment-service`'s own `payment.payments` / `payment.subscriptions` tables, queried
directly at request time via `GET /api/v1/admin/payments/summary` and
`GET /api/v1/admin/subscriptions/summary` (thin proxies to payment-service's
`GET /internal/payments/summary` / `GET /internal/subscriptions/summary`). No recomputation happens in
admin-service — these are the reconciliation source of truth other tiers' figures should agree with.

### Gross Revenue
- **Source**: `payment.payments`.
- **Calculation**: `SUM(amount) WHERE captured_at BETWEEN date_from AND date_to AND status IN (CAPTURED, REFUNDED)`.
- **Definition**: total money actually captured (Razorpay `payment.captured` / `subscription.charged`) in
  the window, before any refunds. `REFUNDED` rows are included deliberately — the money genuinely arrived
  in this period; a later refund is reported separately (below), never by erasing the original capture
  from an already-closed period's history. Proven live: a payment captured in period A and refunded in
  period B still reports its full original amount in period A's gross revenue, unchanged, after the
  refund happens.
- **Freshness**: LIVE. **Currency**: paise, INR.

### Refund Amount
- **Source**: `payment.payments.refunded_amount` / `refunded_at` (added by migration `a4c8e1f9d372`, Part
  J2 — additive, nullable columns; `record_refunded` previously flipped `status` to `REFUNDED` in place
  with no separate `Refund` record and no persisted amount/timestamp).
- **Calculation**: `SUM(refunded_amount) WHERE refunded_at BETWEEN date_from AND date_to`.
- **Completeness semantics**: rows refunded **before** the J2 migration deployed have
  `refunded_amount IS NULL` / `refunded_at IS NULL` and are excluded from the `SUM` entirely — they are
  never counted as a zero-value refund. The response carries `refund_data_complete_since` (the migration's
  deploy timestamp) so a caller can tell "refund data is complete for this period" apart from "refund data
  may be missing here." Proven live: a pre-migration-shaped REFUNDED row (`refunded_amount`/`refunded_at`
  both NULL) contributes `0` to `refund_amount`/`refund_count` for any period, while still correctly
  contributing its original amount to Gross Revenue for the period it was captured in.
- **Freshness**: LIVE. **Currency**: paise, INR.

### Failed Attempted Amount
- **Source**: `payment.payments`, `status = FAILED`.
- **Calculation**: `SUM(amount), COUNT(*) WHERE status = FAILED AND created_at BETWEEN date_from AND date_to`
  (a FAILED row never has `captured_at` set, so `created_at` is used instead).
- **Definition**: attempted, not lost, revenue — no money ever moved. The field is deliberately named
  `failed_attempted_amount`, not `failed_revenue`, so it can't be misread as a loss.
- **Freshness**: LIVE. **Currency**: paise, INR.

### Net Revenue
- **Calculation**: `gross_revenue - refund_amount` for the same window — derived in the response, not
  stored anywhere.
- **Freshness**: LIVE. **Currency**: paise, INR.

### Subscription status distribution
- **Source**: `payment.subscriptions.status`.
- **Calculation**: `SELECT status, COUNT(*) FROM subscriptions GROUP BY status` — a live snapshot, not a
  date-range query ("how many are in each state right now" is inherently a point-in-time question, unlike
  the revenue figures above). Every one of the six status values (`PENDING`, `TRIAL`, `ACTIVE`,
  `PAST_DUE`, `CANCELLED`, `EXPIRED`) is always present in the response, with `0` where a status currently
  has no rows.
- **Freshness**: LIVE. Historical trend of these transitions (new/cancelled/expired counts per day) is a
  separate, pre-existing AGGREGATED-tier metric — see below.

---

## Usage metrics (LIVE tier)

Source of truth: `usage-service`'s durable, append-only `usage.usage_ledger` — never approximated, never a
separate rollup table.

### Current-period usage (`GET /api/v1/admin/usage/platform`, `GET /api/v1/admin/usage/{user_id}`)
- **Source**: `usage.usage_ledger`, `SUM(quantity)` joined to each user's `is_current = true`
  `UsagePeriod`.
- **Metrics**: `monthly_dm`, `monthly_comments`, `monthly_messages` (the combined pool `monthly_dm` and
  `monthly_comments` both count against), `automation_runs`.
- **Freshness**: LIVE, scoped to each user's own current billing period (not a fixed calendar window —
  matches exactly what each user's own `GET /usage` reports, by construction).
- Pre-existing (Usage & Limits Tracking, Phase 10) — unchanged by the Super Admin Control Plane project.

### Usage history (`GET /api/v1/admin/usage/platform/history`) — Part J3, new
- **Source**: `usage.usage_ledger`, queried directly at request time (no new rollup table — this
  deliberately matches usage-service's existing "query-time aggregation, no cron" design rather than
  introducing parallel aggregation infrastructure).
- **Calculation**: `SELECT date_trunc('day', occurred_at AT TIME ZONE 'UTC') AS day, metric,
  SUM(quantity) FROM usage_ledger WHERE occurred_at BETWEEN date_from AND date_to GROUP BY day, metric`,
  for the same four metrics listed above, across **every** user (not scoped to `is_current` periods — a
  historical trend must show what was actually consumed on a given day regardless of any one user's
  present billing-period boundary).
- **Freshness**: LIVE/on-demand. A day with zero consumption for a metric that has activity on other days
  is simply absent from the response, not a zero-valued point.
- **Escalation note**: if admin-dashboard query volume against this ever becomes a performance concern,
  the documented future path is a precomputed daily-summary table — not something built preemptively here.

---

## AGGREGATED-tier metrics (analytics-service, pre-existing — unchanged by Part J)

Served via `GET /api/v1/admin/dashboard/*`, a thin proxy to analytics-service's
`GET /api/v1/platform-analytics/*`. Backed by `analytics.daily_platform_metrics`, populated **hourly** by
`aggregation_worker.py` from `analytics.raw_events` (itself fed by domain events off `sendlo.events`). The
aggregation worker recomputes a trailing 3-day window ending **yesterday** — it never aggregates "today."
Full machine-readable definitions are also available live at `GET /platform-analytics/metric-definitions`;
the table below is the human-readable mirror of that same catalog, current as of this document's writing.

| Metric | Definition | Source | Aggregation |
|---|---|---|---|
| `dau` / `wau` / `mau` | Distinct workspaces active in the trailing 1/7/30-day window | `user.logged_in`, `dm.sent`, `automation.matched`, `workflow.completed` | distinct_count |
| `new_users` | Count of registrations in the period | auth-service: `user.registered` | count |
| `mrr` | Sum of normalized monthly value of subscriptions ACTIVE as of the metric date, from the billing-fact snapshot on the lifecycle event (yearly plans normalized ÷12) | payment-service: `subscription.created/activated/renewed/cancelled/expired` | gauge |
| `arr` | `mrr × 12` | derived | gauge |
| `new_mrr` | MRR from subscriptions newly active vs. the prior day | `subscription.activated/renewed` | gauge |
| `churned_mrr` | MRR lost from subscriptions active yesterday, not today | `subscription.cancelled/expired` | gauge |
| `net_new_mrr` | `new_mrr − churned_mrr` (does **not** include expansion/contraction/reactivated MRR — an upgrade/downgrade on an already-active subscription isn't split out; a known, documented scope limit) | derived | gauge |
| `arpu` | `mrr ÷ paid_subscribers` | derived | ratio |
| `payment_success_rate_pct` | Computed from `payments_succeeded` / `payments_failed` daily counts | payment-service events | ratio |
| `messages_sent` | `dm.sent(success=true)` + `workflow_step.completed(step_type=SEND_DM)` | instagram-service | count |
| `automation_executions` | Count of `automation.matched` | automation-service | count |
| `workflow_completions` / `workflow_failures` | Count of `workflow.completed` by terminal status | instagram-service | count |
| `followers_count` | Latest reported follower count, verbatim from Meta | instagram-service: `instagram_account.profile_snapshot` | gauge, ~24h cadence |

- **Currency/units caveat**: `mrr`/`arr`/`arpu` are stored in `daily_platform_metrics.value` in **paise**,
  the same unit as everywhere else in the platform — there is no separate `currency` column on that table
  (single-currency INR assumption, inherited implicitly rather than fixed in this phase; the LIVE-tier
  revenue endpoints above make the same assumption explicit via a `currency` field, but this AGGREGATED
  table's schema itself was not changed).
- **Freshness**: hourly refresh, 3-day trailing lookback, never includes today. `period=today` is a valid
  request but reads back empty/zero until tomorrow's first aggregation pass — deliberate, not a bug.

---

## Reconciliation notes

The LIVE-tier revenue figures (Gross/Refund/Failed/Net) and the AGGREGATED-tier `mrr`/`arr`/`new_mrr`/
`churned_mrr` are **not the same measurement** and are not expected to be numerically equal for the same
window — Gross Revenue is actual cash captured (a payments-table fact), while MRR is a normalized
run-rate projection from currently-active subscriptions (a subscriptions-table-derived estimate). Both are
individually reconciled against their own source table (proven live during Part J's implementation: a
known Gross Revenue figure was verified to match a direct `SUM(amount) ... GROUP BY status` query against
`payment.payments` for the same window). Treat Gross/Refund/Net as the authoritative cash-reconciliation
numbers and MRR/ARR as the trend/growth numbers — a dashboard should present them as complementary, not
interchangeable.
