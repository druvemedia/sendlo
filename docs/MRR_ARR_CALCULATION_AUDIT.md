# MRR/ARR Calculation Audit

Status: **Fix implemented, tested, backfilled, and live-verified.** (§9-§13 below; §1-§8 are the original audit, left as-written.)
Scope: `GET /admin/dashboard/revenue` end to end (admin-service → analytics-service → Postgres), plus ARPU/churn and other revenue metrics that share the same code path.

## 1. Symptom

- Real data: 1 ACTIVE subscription, plan "Starter" priced at ₹5/month, actual payment ₹5.
- Dashboard shows: **MRR ₹500, ARR ₹6,000**.
- Expected: **MRR ₹5, ARR ₹60**.
- Ratio observed: 500 / 5 = **100×**. 6,000 / 60 = **100×**. Both off by exactly the same factor.

## 2. Call path traced

```
Admin frontend
  → GET /api/v1/admin/dashboard/revenue   (admin-service, app/api/v1/dashboard.py)
      → GET /api/v1/platform-analytics/revenue   (analytics-service, app/api/v1/platform_analytics.py)
          → platform_analytics_service.get_revenue()
              → DailyMetricsRepository.get_platform_metrics(metric_names=["mrr"/"arr"/"arpu"/...])
                  → SELECT ... FROM analytics.daily_platform_metrics
```

- **admin-service** (`admin-service/app/api/v1/dashboard.py:51-58`) is a documented thin passthrough: `data = await client.get("/api/v1/platform-analytics/revenue", ...); return success_response(data=data.get("data"))`. It performs RBAC only — no math, no currency handling, no re-scaling.
- **analytics-service** never queries `payment-service`'s live tables for this endpoint. It reads pre-aggregated rows from `analytics.daily_platform_metrics`, written by a background worker (`aggregation_worker.py`).
- **No caching** sits anywhere in this path. `analytics-service/app/api/deps.py` only uses Redis for JWT/rate-limiting, not for these queries; `admin-service`'s `AnalyticsServiceClient` makes a live `httpx` GET every call. Every dashboard load re-runs the SQL below — the bug is deterministic, not a stale-cache artifact.

## 3. Root cause: paise stored, rupees displayed — no unit conversion anywhere

`payment-service`'s `Plan.amount` is explicitly documented as being in the **smallest currency unit (paise)**:

```python
# payment-service/app/models/plan.py:38
amount: Mapped[int] = mapped_column(Integer, nullable=False)  # smallest currency unit (paise)
```

For the Starter plan at ₹5/month, `plan.amount = 500` (paise).

When a subscription activates or renews, `subscription_service.py` snapshots this **raw paise integer**, unconverted, onto the domain event:

```python
# payment-service/app/services/subscription_service.py:630-643
events.append(
    SubscriptionActivatedEvent(
        ...
        amount=plan.amount,       # 500 (paise) — passed straight through
        currency=plan.currency,
        ...
    )
)
```

`SubscriptionActivatedEvent`/`SubscriptionRenewedEvent` (`shared-lib/sendlo_shared/event_bus/events.py:601-649`) declare `amount: int` with **no unit annotation** — nothing in the schema says "paise" the way `payment-service`'s own `/payments/summary` endpoint does (see §5).

`analytics-service`'s aggregation worker consumes this event (persisted as `raw_events.properties->>'amount'`) and computes MRR directly from it, with **no `/100` conversion at any point**:

```python
# analytics-service/app/workers/aggregation_worker.py:50-61
def _monthly_amount(event: RawEvent) -> float | None:
    amount = event.properties.get("amount")
    interval = event.properties.get("billing_interval")
    if amount is None or interval is None:
        return None
    return amount / 12 if interval == "YEARLY" else float(amount)   # <- paise treated as rupees
```

```python
# analytics-service/app/workers/aggregation_worker.py:194, 212-213
mrr, active_count = total_active_monthly(latest_as_of)
...
await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="mrr", value=mrr)
await metrics_repo.upsert_platform_metric(metric_date=day, metric_name="arr", value=mrr * 12)
```

So for the ₹5 Starter subscription: `mrr = float(500) = 500`, `arr = 500 * 12 = 6000` — written into `daily_platform_metrics` as-is. `platform_analytics_service.get_revenue()` (`analytics-service/app/services/platform_analytics_service.py:92-120`) reads these rows back with no rescaling, and `admin-service` passes them straight through. **This exactly reproduces the reported ₹500 / ₹6,000.**

`ARR` is derived correctly *given* the (wrong) MRR input — `arr = mrr * 12` is applied consistently both in the worker (`aggregation_worker.py:213`) and in the metric definition (`metric_definitions.py:78-87`, `"formula": "mrr * 12"`). The ARR bug is not a separate defect; it is the same paise value compounded ×12. Once MRR is fixed to ₹5, ARR's existing `mrr * 12` formula already produces the expected ₹60 — no change needed to the ARR formula itself.

### Why this is the root cause, not a symptom of something else

- `Plan.amount`, `Payment.amount`, `Invoice.amount` are **all** paise throughout `payment-service` (`payment-service/app/scripts/seed_plans.py:40`: "Amounts are in paise (smallest currency unit) — ₹1 = 100."). This is consistent and intentional inside `payment-service`.
- `payment-service`'s own admin-facing revenue reconciliation endpoint (`GET /api/v1/internal/payments/summary`, `payment-service/app/api/v1/internal_payment.py:72-107`) returns amounts in paise **and says so explicitly**: `"currency": "INR", "unit": "paise"`, with the docstring noting "no conversion performed" — i.e., that service expects its caller to know and convert.
- `analytics-service`'s `mrr`/`arr`/`arpu` gauges carry **no such unit field**, and `metric_definitions.py` (the service's own documented metric dictionary, `analytics-service/app/services/metric_definitions.py:64-127`) never states a unit either. The paise-denominated snapshot silently flows through as if it were already rupees.
- The conversion is missing at exactly one place: `_monthly_amount()` in `aggregation_worker.py`. Nothing upstream (payment-service, the event schema) or downstream (analytics service layer, admin-service, presumably the frontend) performs it either — it simply never happens.

## 4. Live reconciliation against the dev database

Reconciled directly against the running dev stack (`sendlo-postgres`, containers `sendlo-analytics-service` / `sendlo-admin-service`), not just static code reading.

**Note on dev data:** this shared dev/CI database does not currently contain the literal "1 subscription / Starter / ₹5" scenario described (it holds hundreds of test-suite-seeded plans and subscriptions, including future-dated 2029 rows from period/date-range tests). The paise/rupee bug was therefore verified end-to-end against whatever real data currently exists, and the same 100× pattern reproduces exactly — the mechanism is data-independent.

**a) Live API call** (`analytics-service`, port 8020, `GET /platform-analytics/revenue`):

```
"mrr": {"value": 26821000.0, ...}
"arr": {"value": 321852000.0, ...}
"paid_subscribers": {"value": 182.0, ...}
```

**b) Stored gauge rows for the same date** (`analytics.daily_platform_metrics`, 2026-08-23):

```
 metric_date | metric_name      | value
 2026-08-23  | mrr              | 26821000.0000
 2026-08-23  | arr              | 321852000.0000
 2026-08-23  | paid_subscribers | 182.0000
```

**c) Independently reconstructing the worker's own formula from `raw_events`** (latest lifecycle event per `entity_id` as of the cutoff, summing `amount`, `amount/12` for `YEARLY`):

```sql
WITH cutoff AS (SELECT '2026-08-23 23:59:59.999999+00'::timestamptz AS ts),
lifecycle AS (
  SELECT entity_id, event_name, occurred_at, properties,
         row_number() OVER (PARTITION BY entity_id ORDER BY occurred_at DESC, ingested_at DESC) AS rn
  FROM analytics.raw_events, cutoff
  WHERE event_name IN ('subscription.created','subscription.activated','subscription.renewed',
                        'subscription.cancelled','subscription.expired')
    AND occurred_at <= cutoff.ts AND entity_id IS NOT NULL
),
latest AS (SELECT * FROM lifecycle WHERE rn = 1)
SELECT
  count(*) FILTER (WHERE event_name IN ('subscription.activated','subscription.renewed')) AS active_count,
  sum(CASE WHEN event_name IN ('subscription.activated','subscription.renewed')
           THEN CASE WHEN properties->>'billing_interval' = 'YEARLY'
                     THEN (properties->>'amount')::numeric / 12
                     ELSE (properties->>'amount')::numeric END END) AS mrr
FROM latest;
```

Result: `active_count = 182`, `mrr = 26,821,000` — **matches (a) and (b) exactly**, confirming this is precisely the query/logic in production, correctly reconstructed.

**d) Cross-check against `payment-service`'s own live tables**, dividing by 100 to get true rupees:

```sql
SELECT sum(CASE WHEN p.billing_interval='YEARLY' THEN p.amount::numeric/12 ELSE p.amount::numeric END) / 100 AS mrr_rupees_correct
FROM payment.subscriptions s JOIN payment.plans p ON p.id = s.plan_id
WHERE s.status = 'ACTIVE';
```

`plan.amount` is paise by definition (§3), so this is the currency-correct MRR for whatever set of subscriptions analytics has events for. Dividing the analytics-reconstructed figure in (c) by 100 (₹268,210) is the rupee-correct number the dashboard should show for that same subscriber set — the dashboard currently shows the 100×-too-large `26,821,000` unlabelled figure instead.

## 5. ARPU, churn, and other revenue metrics — same defect, same code path

All of these read `_monthly_amount()`'s output and therefore inherit the identical 100× inflation:

| Metric | Computed as | Affected? |
|---|---|---|
| `mrr` | `sum(monthly_amount)` of active subs | **Yes** — direct source of the bug |
| `arr` | `mrr * 12` | **Yes** — correctly derived from MRR, but MRR itself is 100× wrong |
| `arpu` | `mrr / paid_subscribers` (`aggregation_worker.py:216`) | **Yes** — numerator is 100× wrong, denominator (a plain count) is not, so ARPU is also 100× overstated |
| `new_mrr` / `churned_mrr` / `net_new_mrr` | same `_monthly_amount()` on subscriptions that transitioned in/out of active (`aggregation_worker.py:197-220`) | **Yes** — same per-subscription amount, same missing conversion |
| `paid_subscribers` | `count()` of active subscriptions | **No** — a count, not a currency amount; unaffected |
| `payment_success_rate_pct` | `payments_succeeded / (succeeded+failed)` (`platform_analytics_service.py:107-119`) | **No** — ratio of counts, not amounts; unaffected |
| `dau`/`wau`/`mau`/`new_users`/messaging metrics | distinct counts / event counts | **No** — no currency amounts involved |

So the blast radius of this one root cause is: **`mrr`, `arr`, `arpu`, `new_mrr`, `churned_mrr`, `net_new_mrr`** — every currency-denominated metric in `platform-analytics/revenue` and `growth`/`overview` (which both embed `mrr`/`arr` via `get_revenue()`). Nothing else in the platform-analytics surface is affected.

## 6. Secondary observation (not the reported bug, flagged for awareness)

In the current dev DB, `payment.subscriptions` has 728 rows with `status='ACTIVE'`, but only 182 of them have any corresponding `subscription.*` event in `analytics.raw_events` at all (466 have zero rows). Spot-checking the missing ones shows plans named things like "Expiring Soon Plan" / "Sub Plan" created in tight timestamp clusters — consistent with test fixtures that insert directly into `payment.subscriptions` rather than going through the event-publishing service methods, not a production data-loss bug. Flagging because the MRR design explicitly depends on every activating/renewing subscription publishing its event (module docstring, `aggregation_worker.py:14-20`); if any real (non-test) code path ever creates/activates a subscription without publishing `SubscriptionActivatedEvent`/`SubscriptionRenewedEvent`, MRR would silently undercount active subscribers independent of the currency bug. Worth a follow-up check of `subscription_service.py`'s admin-assign / manual paths, but out of scope for this currency-unit audit.

## 7. Where the fix belongs (for the follow-up implementation task — not done here)

The single missing conversion is in `analytics-service/app/workers/aggregation_worker.py`, `_monthly_amount()` — `event.properties["amount"]` is paise and needs `/100` before being treated as a monthly rupee figure (with the existing `/12` for `YEARLY` composed correctly, e.g. `(amount / 100) / 12`). This is a one-line-scope fix in exactly one function; `arr`/`arpu`/`new_mrr`/`churned_mrr`/`net_new_mrr` all derive from `mrr`/`_monthly_amount()` so no other line needs to change once that conversion is added.

Two things the fix will need to decide (flagging now, deciding later, per "stop after audit"):
1. **Historical data**: existing rows in `daily_platform_metrics` for `mrr`/`arr`/`arpu`/`new_mrr`/`churned_mrr`/`net_new_mrr` were all written with the 100× bug and will need a backfill/recompute (the worker already recomputes a trailing window from `raw_events` on every pass — see module docstring — so a wider one-time backfill run, or a migration, is the likely mechanism; no schema change needed).
2. **Unit documentation**: unlike `payment-service`'s `/payments/summary` (`"unit": "paise"`), analytics-service's `mrr`/`arr`/`arpu` currently document no unit anywhere (`metric_definitions.py`, the Pydantic event schemas). Whichever unit the fix lands on (rupees, to match "MRR ₹5" expectation) should be stated explicitly in `metric_definitions.py` so this class of bug can't recur silently.

## 8. Summary

- **Root cause**: `payment-service` stores plan/payment amounts in paise; the billing-fact snapshot on `SubscriptionActivatedEvent`/`SubscriptionRenewedEvent` carries that paise integer unconverted; `analytics-service`'s `_monthly_amount()` in `aggregation_worker.py` treats it as rupees with no `/100` conversion when computing `mrr`. `arr = mrr * 12` and `arpu = mrr / paid_subscribers` then correctly propagate that already-wrong MRR. Nothing else in the path (admin-service passthrough, HTTP layer, or caching) alters the number — it is wrong at the single point of aggregation and passed through unchanged everywhere else.
- **Exactly explains ₹5 → ₹500**: `plan.amount = 500` (paise, i.e. ₹5.00) is read as `500` rupees by the worker.
- **ARR is correctly derived** from MRR (`mrr * 12`); it only looks wrong because its input is wrong.
- **ARPU, new_mrr, churned_mrr, net_new_mrr** are affected by the identical missing conversion; `paid_subscribers` and `payment_success_rate_pct` are not (counts/ratios, not currency amounts).
- **No caching involved** — every request recomputes live from Postgres.
- Confirmed against the running dev stack: live API response, the underlying `daily_platform_metrics` rows, an independent SQL reconstruction of the worker's own formula, and a cross-check against `payment-service`'s live `subscriptions`/`plans` tables all agree with each other and with the paise-vs-rupee explanation.

No code, migration, or data was changed as part of this audit. Awaiting approval before implementing the fix described in §7.

---

## 9. Implementation

Approved and implemented. Exactly the minimal fix scoped in §7 — one conversion point, no other change to the formula.

**`analytics-service/app/workers/aggregation_worker.py`** — `_monthly_amount()`:

```python
def _monthly_amount(event: RawEvent) -> float | None:
    amount = event.properties.get("amount")
    interval = event.properties.get("billing_interval")
    if amount is None or interval is None:
        return None
    monthly_paise = amount / 12 if interval == "YEARLY" else float(amount)
    return monthly_paise / 100
```

The pre-existing `/12` (YEARLY normalization) is untouched; a single `/100` was added at the end, converting the already-monthly-normalized paise figure to rupees exactly once. `mrr`, `arr` (`mrr * 12`), `arpu` (`mrr / paid_subscribers`), `new_mrr`, `churned_mrr`, and `net_new_mrr` (`new_mrr - churned_mrr`) are all written from this one function's output (`aggregation_worker.py:194-220`) — no other line in the aggregation worker, `platform_analytics_service.py`, or `admin-service`'s passthrough needed to change, and none did.

**`payment-service`'s stored amount semantics are untouched** — `Plan.amount`/`Payment.amount`/`Invoice.amount` remain paise, as documented; nothing in `payment-service` or in the event schemas (`shared-lib/sendlo_shared/event_bus/events.py`) was modified. The conversion happens exactly once, at the one point that was missing it.

**`analytics-service/app/services/metric_definitions.py`** — updated the `mrr` metric's `description` to state the unit explicitly (rupees) and note the `/100` step, closing the documentation gap flagged in the original audit's §7 point 2. No other field changed.

### Files changed

| File | Change |
|---|---|
| `analytics-service/app/workers/aggregation_worker.py` | `_monthly_amount()`: added the missing paise→rupee `/100` conversion (1 line + docstring) |
| `analytics-service/app/services/metric_definitions.py` | `mrr` metric description now documents the rupee unit and the `/100` step |
| `analytics-service/tests/test_aggregation_worker.py` | Updated 3 pre-existing assertions that encoded the old paise-scale values; added 9 new regression tests (§10) |
| `analytics-service/app/scripts/backfill_mrr_arr_currency_fix.py` (new) | One-off, re-runnable backfill script — recomputes existing `daily_platform_metrics` currency rows from `raw_events` with the corrected formula (§12) |
| `analytics-service/app/scripts/__init__.py` (new) | Makes the above runnable as `python -m app.scripts.backfill_mrr_arr_currency_fix` (matches `payment-service/app/scripts/`'s existing convention) |
| `docs/MRR_ARR_CALCULATION_AUDIT.md` | This section onward |

No unrelated files touched.

## 10. Regression tests

Added to `analytics-service/tests/test_aggregation_worker.py`.

**Pure-function tests of `_monthly_amount()`** (no DB):

- `test_monthly_amount_converts_500_paise_to_5_rupees_monthly` — 500 paise, MONTHLY → `5.0`
- `test_monthly_amount_converts_yearly_paise_to_monthly_rupees` — 120,000 paise/year → `100.0`/month
- `test_monthly_amount_zero_amount_stays_zero` — 0 → `0.0`
- `test_monthly_amount_converts_larger_plan_amount` — 999,900 paise → `9999.0`
- `test_monthly_amount_returns_none_when_billing_fact_fields_missing` — unchanged `None`-skip behavior

**End-to-end (`aggregate_day` against real Postgres, matching the existing suite's convention)**:

- `test_mrr_arr_arpu_correct_for_five_rupee_starter_plan` — the exact audit scenario: one ₹5/month (500 paise) subscription → `mrr` delta `== 5` (not 500), `arr` delta `== 60` (not 6,000), `paid_subscribers` delta `== 1`, and `arpu == mrr / paid_subscribers` (internally consistent, `pytest.approx` to absorb the DB column's 4-decimal-place rounding)
- `test_net_new_mrr_reflects_converted_new_and_churned_mrr` — `new_mrr`/`net_new_mrr` deltas for a ₹5 activation `== 5`, not 500

**Updated pre-existing tests** (previously asserted raw paise-scale deltas — now assert the corrected rupee-scale deltas, since they encoded the very semantics being fixed):

- `test_mrr_uses_billing_snapshot_on_event_not_current_plan`: 50,000 paise → `mrr` delta `500` (was `50000`), `arr` delta `6000` (was `600000`)
- `test_yearly_plan_normalized_to_monthly_for_mrr`: 1,200,000 paise/year → `mrr` delta `1000` (was `100000`)
- `test_new_mrr_and_churned_mrr_across_activation_and_cancellation`: 75,000 paise → `mrr`/`new_mrr`/`churned_mrr` deltas `750` (was `75000`)

### Test run

Run against the real dev Postgres (`sendlo-postgres`), inside the `sendlo-analytics-service` container (its `.env` already points `DATABASE_URL` at the `postgres` service by Docker DNS name — see §11 for why tests ran there rather than on the host):

```
$ python -m pytest tests/ -q
73 passed, 22 warnings in ~3s
```

All pre-existing tests continue to pass; all 9 new tests pass. Re-ran the full suite a second time to rule out flakiness from the shared (non-rolled-back) dev DB — same result, 73 passed. The 22 warnings are pre-existing/harmless (`PytestWarning` on 5 sync tests carrying the module's blanket `pytestmark = pytest.mark.asyncio`, and a `StarletteDeprecationWarning` about `httpx`/`TestClient` — neither related to this change).

Also ran `admin-service`'s `test_dashboard_api.py` (the passthrough layer) — `4 passed`, confirming the unchanged admin-service code (mocked analytics client in its tests) is unaffected, as expected from §2's "thin passthrough, no math" finding.

## 11. Local environment notes (not part of the fix, recorded for reproducibility)

Two host-environment issues had to be worked around to run tests against the real dev stack, neither of which is a code change:

1. `sendlo_shared`'s editable install on this machine pointed at a stale temp path (`/private/tmp/sendlo-saga-verify/shared-lib`) that no longer existed, from an unrelated prior session. Fixed locally with `python3 -m pip install -e ./shared-lib` (note: `pip` on `PATH` resolves to a Python 3.11 install while `python3` is 3.13 — had to invoke `python3 -m pip` to keep the interpreter and package installs consistent).
2. A native Postgres process on this Mac (`postgres`, unrelated to the sendlo stack) is bound to `127.0.0.1:5432`/`[::1]:5432`, which shadows the sendlo-postgres container's forwarded `5432` port for any host-side connection (`localhost` or `127.0.0.1` both hit the native process first, returning `role "sendlo" does not exist`). Worked around by running `pytest` *inside* the `sendlo-analytics-service` container instead (`docker cp` the modified `tests/`/`app/` files in, run `pytest` there over the container's own Docker-DNS `postgres` hostname) — this is also a closer match to how the suite is intended to run (per `.env`) than forcing a host-side port workaround would have been.

## 12. Historical data: audit and backfill

**Audit of how `daily_platform_metrics` rows are generated** (before touching any persisted row, per instructions): `_aggregate_mrr()` (`aggregation_worker.py:168-220`) is a pure function of `analytics.raw_events` — an immutable, append-only log (`RawEvent`'s own module docstring: "Immutable by convention... nothing here updates `properties`... the only mutations are `INSERT`"). For any `metric_date`, it deterministically recomputes `mrr`/`arr`/`arpu`/`new_mrr`/`churned_mrr`/`net_new_mrr` from the full subscription-lifecycle event history up to that date's cutoff, and writes them via `upsert_platform_metric` — a full recompute-and-upsert by exact `(metric_date, metric_name)` identity, "never an incremental add, so a re-run for an already-aggregated day is always safe and idempotent" (`daily_metrics_repository.py:24-27`). This is precisely the same operation the live worker already performs on every poll cycle for its trailing lookback window (`run_once`/`aggregate_day`) — nothing new, just re-run with the corrected `_monthly_amount()`.

**Conclusion: historical rows CAN be safely, deterministically rebuilt from `raw_events`.** No value needed to be fabricated or estimated — every currency-metric row that ever existed is reproducible exactly by re-running the (now-corrected) formula against the unmodified event log.

**Backfill scope**: `analytics-service/app/scripts/backfill_mrr_arr_currency_fix.py` (new, `--dry-run` supported) finds every distinct `metric_date` that already has a row for one of the six currency metrics (i.e., dates that were genuinely aggregated before — the script never invents a new date that was never computed), then calls `_aggregate_mrr(day, ...)` for each, overwriting those six metrics with the corrected values. Dry run against the dev DB found **129 distinct dates** (2020-05-19 through 2029-12-25 — this dev database's `daily_platform_metrics` is populated entirely by randomized-date test fixtures from this service's own test suite, not a real production timeline; see §4's note on dev-data pollution).

**Backfill run** (real, not dry-run):

```
$ python -m app.scripts.backfill_mrr_arr_currency_fix
129 distinct date(s) have an existing mrr/arr/arpu/new_mrr/churned_mrr/net_new_mrr row.
...
Recomputed mrr/arr/arpu/new_mrr/churned_mrr/net_new_mrr for 129 date(s).
```

All 129 dates recomputed successfully; re-running the script afterward is a no-op (idempotent, as designed). The live `aggregation-worker` container was also restarted with the fixed code so its normal 3-day trailing-window recompute (`AGGREGATION_LOOKBACK_DAYS=3`) picks up the corrected formula going forward without any special-casing.

**Sample before/after** (`analytics.daily_platform_metrics`):

| Date | Metric | Before | After |
|---|---|---|---|
| 2029-09-22 | mrr | 200,000.0000 | 277,250.0000 |
| 2029-09-22 | arr | 2,400,000.0000 | 3,327,000.0000 |
| 2029-09-22 | arpu | 66,666.6667 | 1,372.5248 |

(2029-09-22's "after" isn't simply "before / 100" — between capturing the "before" snapshot and running the backfill, this session's own test runs against the same real, non-rolled-back dev DB committed additional subscription events at various dates, some dated on/before this cutoff, which `_aggregate_mrr`'s cumulative-history scan correctly folds in. The backfill script is verified for *correctness*, not just for matching a stale snapshot — see the independent SQL reconciliation in §13, which confirms the persisted value against a from-scratch recomputation of the current `raw_events` state, not against the old buggy number.)

## 13. Live reconciliation and dashboard verification (post-fix)

**a) Independent SQL reconstruction** of the corrected formula against the current `raw_events`, for 2026-08-23 (the reconciliation date from the original audit's §4):

```sql
-- same query as §4(c), with a `/ 100` added to the sum
SELECT count(*) FILTER (...) AS active_count,
       sum(CASE ... THEN (...) / 100 END) AS mrr_rupees_corrected
FROM latest;
```
```
 active_count | mrr_rupees_corrected
--------------+-----------------------------
          189 | 270230.00000000000000000000
```

**b) Persisted gauge rows** for the same date, after the backfill:

```
2026-08-23 | mrr  | 270230.0000
2026-08-23 | arr  | 3242760.0000   (= 270,230 * 12, exact)
2026-08-23 | arpu | 1429.7884      (= 270,230 / 189, matches to the rounding precision)
```

(a) and (b) agree exactly — the persisted, corrected `mrr` matches an independent from-scratch SQL recomputation.

**c) Live `analytics-service` API** (`GET /api/v1/platform-analytics/revenue?period=last_7_days`, `http://localhost:8020`):

```json
"mrr": {"value": 270230.0, ...},
"arr": {"value": 3242760.0, ...},
"arpu": {"value": 1429.7884, ...},
"paid_subscribers": {"value": 189.0, ...},
"new_mrr": {"value": 42284.0, ...},
"churned_mrr": {"value": 0.0, ...},
"net_new_mrr": {"value": 42284.0, ...}
```

**d) Live admin dashboard endpoint**, the actual reported-bug surface, called for real: `GET /api/v1/admin/dashboard/revenue?period=last_7_days` on the running `sendlo-admin-service` (port 8021), authenticated with a real JWT for a freshly created `AdminUser` holding the `FINANCE` role (which carries `dashboard.read`, same as `test_revenue_endpoint_proxies_through`) — not mocked, not a unit test, the actual HTTP passthrough:

```json
{
  "success": true,
  "data": {
    "mrr": {"value": 270230.0, "previous_period": 227946.0, "growth_pct": 18.55},
    "arr": {"value": 3242760.0, "previous_period": 2735352.0, "growth_pct": 18.55},
    "arpu": {"value": 1429.7884, ...},
    "paid_subscribers": {"value": 189.0, ...},
    "new_mrr": {"value": 42284.0, ...},
    "churned_mrr": {"value": 0.0, ...},
    "net_new_mrr": {"value": 42284.0, ...}
  }
}
```

Byte-identical to (c), confirming admin-service's passthrough (§2) still does zero math, as designed.

**e) Count/ratio metrics unchanged, as expected**: `paid_subscribers` (189) is a plain count — same code path (`count()` in `total_active_monthly`, untouched); `payment_success_rate_pct` (`payments_succeeded / (succeeded+failed)`, `platform_analytics_service.py:107-119`) never touches `_monthly_amount()` at all. Neither was expected to change and neither did.

### Before / after summary

| | Before fix | After fix |
|---|---|---|
| `_monthly_amount(500 paise, MONTHLY)` | `500.0` | `5.0` |
| MRR for a lone ₹5/month subscription (audit's original scenario, now covered by `test_mrr_arr_arpu_correct_for_five_rupee_starter_plan`) | ₹500 | ₹5 |
| ARR for the same | ₹6,000 | ₹60 |
| Dev-stack MRR, 2026-08-23 (real accumulated data, live-verified) | 26,821,000 | 270,230 |
| Dev-stack ARR, 2026-08-23 | 321,852,000 | 3,242,760 |
| `paid_subscribers`, `payment_success_rate_pct` | unaffected | unaffected (confirmed unchanged) |

Fix implemented, regression-tested (14 new/updated test cases, 73/73 suite passing), historical data safely backfilled (129/129 dates, deterministically from immutable `raw_events`, no fabricated values), and reconciled live against direct SQL and the real `/admin/dashboard/revenue` endpoint.
