# Unified Business Analytics: Audit and Plan (Task 16, Phase 1)

**Date:** 2026-12-21. **Status:** approved the same day (D1–D5, with conditions) and built on `feature/business-analytics`;
not released. This is the plan as approved. Current behaviour: [contract](../frontend-integration/16-business-analytics.md),
[release and operation](../operations/runbook.md#56-business-analytics-task-16).
**Code audited:** backend `0bfa714`, web `4a2015c`, mobile `e29b954` (all `main`).
**Production:** inspected read-only on 2026-12-21 (deployed revision, containers, three non-secret settings, aggregate
row counts). Nothing was changed.

Labels: **[code]** read in the repository, **[prod]** seen in production, **[Google]** stated in Google's
documentation, **[assumed]** not verified.

---

## 1. Summary

1. **The Google Performance API already works in production.** `gmb-service` calls it for GMB audits. Both audits still
   stored there finished with Performance `OK` and 400 days of daily data (2025-11-03 to 2026-12-07) **[prod]**. No new
   API access or OAuth scope is needed. What is missing is a scheduled sync, storage, endpoints and screens.
2. **Google's storage policy shapes the design.** API content may be stored for at most 30 days and "cannot be
   manipulated or aggregated in any way" **[Google]**. We therefore can't build up a permanent Google history. We can
   keep a cache that is re-fetched before it expires, because Google returns 400 days on each request. The aggregation
   wording needs an owner decision (section 14, D1).
3. **Review totals are wrong for large profiles today.** Sync reads at most 1,000 reviews. One live location has 1,073
   stored rows, and only about 1,000 were seen by the latest sync **[prod]**. The others are deleted as they reach 30
   days. Google sends the true total and average with every sync response, but the code discards them.
4. **The current "previous period" is not month over month.** It compares with the same number of days just before the
   range. For 1-21 December it uses 10-30 November, not 1-21 November **[code]**.
5. **Several zeros on the current analytics page are not real.** "Today" is always 0, and a day without a follower
   reading is drawn as 0 **[code]**.
6. **QR campaigns can't be matched to Google locations.** The two services have separate location tables with no link.
7. **Instagram automation data stopped on 2026-08-31** **[prod]**. A quiet chart may mean that no webhooks arrive, so
   it must not be shown as "0 activity".

---

## 2. Existing analytics capabilities

| Where | What it does | Limits |
|---|---|---|
| `analytics-service`, `/api/v1/analytics/*` | Daily per-user totals built from bus events: messages sent, automation matches, workflow completed/failed, followers, media count | UTC days, never includes today, Instagram only, no GMB, review or WhatsApp events |
| `review-service`, `/api/v1/review/analytics/*` | Live queries: overview, funnel, campaigns, timeseries, ratings, services. Filters by campaign and location | UTC days, one business per request, range up to 366 days |
| `gmb-service` audit | Performance and search keywords, fetched during an audit | Weekly evidence inside one audit, deleted after 30 days, not a dashboard |
| Shared `sendlo_shared.period` | Date presets and the previous equal-length period | No calendar month-over-month, year-over-year or partial-period label |
| Web `/analytics` | Seven Instagram tabs, Recharts | No Google, posts, reviews or QR data |
| Web `/reviews/analytics` | Review Collector analytics with filters kept in the URL | Separate from `/analytics` |
| Mobile Analytics tab (`/results`) | Review Collector for a chosen range, plus all-time GMB post and review totals | Its own comment says no Google analytics endpoint exists |

**Reusable parts.** Web: Recharts, the validated `--series-1..3` chart colours, `AuditPerformanceChart` (draws missing
weeks as gaps), `GmbLocationSwitcher`, skeletons, URL filter state. Mobile: `DashboardScreen`, `Surface`, `Skeleton`,
`EmptyState`, `CustomRangeSheet`. Mobile has no chart library, only a bar chart built from views.

---

## 3. Metrics: existing and missing

### 3.1 Google Business Profile (source: Google)

| Metric | Google name | Status |
|---|---|---|
| Impressions on Search (mobile, desktop) | `BUSINESS_IMPRESSIONS_*_SEARCH` | Already fetched for audits |
| Impressions on Maps (mobile, desktop) | `BUSINESS_IMPRESSIONS_*_MAPS` | Already fetched for audits |
| Call clicks | `CALL_CLICKS` | Already fetched for audits |
| Website clicks | `WEBSITE_CLICKS` | Already fetched for audits |
| Direction requests | `BUSINESS_DIRECTION_REQUESTS` | Already fetched for audits |
| Bookings (Reserve with Google) | `BUSINESS_BOOKINGS` | Already fetched for audits |
| Search keywords, monthly | `searchkeywords.impressions.monthly` | Already fetched for audits |
| Messaging clicks | `MESSAGING_CLICKS` | **New**: add to the request |
| Food menu clicks | `BUSINESS_FOOD_MENU_CLICKS` | **New**: add to the request |
| Conversations, food orders | `BUSINESS_CONVERSATIONS`, `BUSINESS_FOOD_ORDERS` | **Leave out**: deprecated by Google |
| Views or clicks per Google post | none | **Not available**: Google ended it on 2023-02-20 with no replacement |
| Completed calls, store visits, unique customers | none | **Not available**: never to be implied |

Definitions the screens must keep **[Google]**:

- Impressions count one person once per day. Adding up days does not give unique customers.
- Keyword counts are unique users per month. Low counts arrive only as "below N" and must be shown that way.
- Only daily data exists.

**Zero or unavailable?** Google sends a dated entry with no value for a zero day. A day that isn't returned is missing.
Messaging, bookings and menu clicks can be empty either because nothing happened or because the feature isn't used.
Rule: if such a metric has no value in the whole history, show "Not reported by Google", not 0.

### 3.2 Sendlo data

| Metric | Status | Source and caveat |
|---|---|---|
| Posts published, scheduled, failed, unknown | Available, needs an endpoint | `gmb_post_generation_attempts`, `gmb_post_schedules`. A failed post that is retried successfully keeps no trace of the failure |
| Publishing success rate | Available | Published / (published + failed). "Unknown" outcomes are shown separately |
| Post activity over time | Available | `published_at` |
| Reviews received, by day | Available | `gmb_reviews.google_create_time`. Complete for recent periods, limited to the 1,000 most recently updated |
| Total reviews and average rating | **Wrong above 1,000** | Must use Google's `totalReviewCount` and `averageRating` |
| Rating distribution | Available, partial above 1,000 | Must say "based on the latest 1,000 reviews" when that applies |
| Replied, unanswered, response rate | Available | Same limit as above |
| Average response time | Approximate | Google gives the time a reply was last edited, not first sent. Show the median and label it |
| AI replies generated, published, edited | Available | `gmb_reply_generation_attempts`. Rows are deleted with their review |
| QR page opens and sessions | Available | Sessions kept indefinitely. Page opens exist only in an outbox pruned after 14 days |
| QR scans as distinct from link opens | **Missing** | The QR and the shared link are the same URL |
| Unique scans | **Not reliable** | Only a hashed IP exists. Shared networks merge people, and it is erased after 90 days |
| Results per campaign and Sendlo location | Available | review-service |
| Results per Google location | **Missing** | No link between the two location tables |
| Instagram workflows: total, success, failure | Available | Ends 2026-08-31 in production. Skipped runs are not counted |
| Google auto-replies and automatic posts | Available, needs an endpoint | Reply `origin`, series occurrences. Not in any analytics today |
| Instagram followers and media count | Available | Daily snapshot |
| Instagram likes and comments per post | Stored, current value only | No history |
| Instagram reach and impressions | **Missing** | Needs the `instagram_business_manage_insights` permission, Meta review and reconnection **[assumed]** |
| WhatsApp messages | Tables exist, **no accounts or messages** in production | Hide until an account is connected |
| Calls through Sendlo, website enquiries, link clicks | **Not instrumented** | `link.clicked` is defined, but nothing publishes it |

### 3.3 Missing instrumentation

1. QR or link source on review sessions (section 6). Existing sessions stay "source not recorded".
2. Google's review total and average for each location.
3. Analytics doesn't subscribe to `public_reply.sent`, so public replies are not counted.
4. No event or table for website enquiries or tracked calls. Out of scope: omit them, don't show 0.

---

## 4. Problems found in existing code

| # | Problem | Evidence | Plan |
|---|---|---|---|
| F1 | Review totals stop at 1,000 per location, and older rows are then deleted | `gmb_review_sync_max_pages` 20 x 50. Production: 1,073 rows, 1,001 seen by the latest sync | Store Google's own total and average |
| F2 | Reviews deleted on Google still count for up to 30 days | Sync only inserts and updates | Count only rows seen by the latest complete sync, for locations under the cap |
| F3 | Month to date is compared with the wrong days | `DateRange.previous()` | New comparison helper; the old one stays unchanged for its current users |
| F4 | "Today" is always 0 on `/analytics` | The aggregation worker excludes today | Show "available tomorrow" on the new dashboard |
| F5 | Missing follower readings are drawn as 0 | `_daily_series` | New endpoint returns null, and the chart shows a gap |
| F6 | From 0 to 0 is shown as "New" or a dash | `growth_pct` returns null for both cases | Return a clear state (section 9) |
| F7 | The mobile location list is a live Google call, limited to 10 per minute | `GET /gmb/accounts/{id}/locations` | Dashboard uses a new database-only list |

F3 to F6 are fixed for the new dashboard only. Existing endpoints keep their documented behaviour (AGENTS.md section 3).

---

## 5. Google API access and OAuth

| Requirement | Status |
|---|---|
| Performance API enabled for the project | **Yes [prod]** |
| Quota | Default is 300 requests a minute **[Google]**. The project's actual value should be read in the Cloud Console |
| Scope `business.manage` | **Already requested**; it covers every call needed |
| Token refresh, revoked access, one retry after a 401 | Exists in `GmbOAuthService` |
| Error types for 401, 403, 404, 429 and `Retry-After` | Exist in `google_client.py` |
| History available | 400 days confirmed **[prod]**. Google documents no limit |
| Data delay | We request data up to 3 days ago, and it arrives **[prod]**. Google documents no delay |
| OAuth app published, not in "Testing" | **Owner to confirm.** In November, access was lost 7 days after each connection. If that continues, sync stops weekly |

**Load:** one request per location per day covers all metrics, plus a few keyword requests a week. That is negligible
against 300 a minute.

---

## 6. Database changes

All additive. No existing column changes meaning.

**`gmb` schema** (current head `b8d3f6a1c5e9`)

| Change | Purpose |
|---|---|
| `gmb_performance_daily`: location, date, metric, value (nullable), `fetched_at`, `expires_at`. Unique on location + date + metric | Daily values exactly as Google returned them |
| `gmb_performance_keywords`: location, month, keyword, value or threshold, `fetched_at`, `expires_at` | Monthly keywords |
| `gmb_performance_sync`: one row per location with status, reason, data-through date, last success, next run, claim | Scheduling and freshness |
| `gmb_locations`: Google's review total, average rating and time read | Fixes F1. Expires with the other Google content |

**`review` schema** (current head `f5e1b3c7a6d2`)

| Change | Purpose |
|---|---|
| `locations.gmb_location_id`, nullable, no cross-schema foreign key | The owner links a QR location to a Google location |
| `review_sessions.source`, nullable (`QR`, `LINK`) | Separates scans from link opens, if D3 is approved |

**`analytics` schema:** no change.

The two performance data tables are emptied for a location when its account is disconnected, deleted or moved to another
Sendlo user. New tables must also be added to `TABLE_DELETION_POLICY`, which a test enforces.

---

## 7. Architecture

```
Google Performance API ──daily──> gmb-performance-worker ──> gmb schema ──> /api/v1/gmb/analytics/*     (Google + posts + replies)
Google Reviews API ─────existing sync──────────────────────> gmb schema ─┘
QR collector ───────────────────> review schema ─────────────────────────> /api/v1/review/analytics/*  (QR)
Event bus ──> analytics-service ──> daily_workspace_metrics ─────────────> /api/v1/analytics/*          (Instagram)
                                                                              │
                            web and mobile load each source separately ───────┘
```

**Each service reports on the data it owns, and the apps put the sections together.** Reasons:

- Google content stays in the one service that has the tokens, ownership checks and 30-day deletion.
- One slow or disconnected source doesn't break the rest of the page.
- Google and Sendlo numbers can't be merged by accident, because each block names its source.
- `analytics-service` is designed not to call other services.

*Alternative considered:* copy everything into `analytics-service`. Rejected: it would duplicate Google content outside
its deletion rules and expose it to a second purge path.

A new shared module, `sendlo_shared.comparison`, does the period and change calculations for all three services.

### API

| Endpoint | Returns |
|---|---|
| `GET /gmb/analytics/locations` | The owner's locations from the database, with connection and freshness state |
| `GET /gmb/analytics/performance` | Google metrics with comparison and daily trend |
| `GET /gmb/analytics/keywords` | Keywords for a month, with "below N" values kept |
| `GET /gmb/analytics/reviews` | Totals, distribution, response rate and time, AI replies |
| `GET /gmb/analytics/posts` | Published, scheduled, failed, success rate, activity |
| `GET /gmb/analytics/automation` | Auto-replies and automatic posts |
| `GET /gmb/analytics/compare-locations` | One row per location |
| `GET /gmb/analytics/insights` | Rule-based insights with their evidence |
| `GET /review/analytics/summary` | QR totals across all of the owner's businesses, by campaign and location |
| `GET /analytics/automation-summary` | Instagram automation with the new comparison format |

Common parameters: `period`, `date_from`, `date_to`, `compare` (`previous` or `year`), `location_id` (optional).

```json
{
  "metric": "call_clicks", "source": "google", "state": "ok",
  "current": 84, "previous": 70, "difference": 14, "change_pct": 20.0, "change_state": "up",
  "period":   {"from": "2026-12-01", "to": "2026-12-18", "partial": true},
  "compared": {"from": "2026-11-01", "to": "2026-11-18"},
  "data_through": "2026-12-18", "synced_at": "2026-12-21T04:10:00Z",
  "trend": [{"date": "2026-12-01", "value": 5}, {"date": "2026-12-02", "value": null}]
}
```

`state` is one of `ok`, `partial`, `not_reported`, `not_connected`, `reconnect_required`, `not_synced_yet`,
`unavailable`. `current` is a number only for `ok` and `partial`.

---

## 8. Background sync and caching

- New `gmb-performance-worker`, built like the existing workers: row claims, heartbeat, clean shutdown and the
  account-restriction gate.
- Each enabled location syncs **once a day** with random spread. One request returns the full 400 days, so the whole
  window is replaced in one transaction. That makes repeats harmless, picks up Google's later corrections and keeps
  every row under 30 days old. A partial fetch would save no requests.
- Keywords refresh weekly.
- 429 and 5xx: retry with backoff, honouring `Retry-After`. 401: one forced token refresh. 403 and 404: stop until the
  next day and record the reason. Revoked access: mark `reconnect_required`.
- After a failure the last good data stays visible with its date until it expires. It is never replaced with zeros.
- Opening the dashboard **never** calls Google.
- Controlled by `GMB_ANALYTICS_ENABLED`, off by default.
- Mobile already limits its saved cache to 24 hours, which fits the storage policy.

---

## 9. Comparison rules

| Choice | Compared with |
|---|---|
| Today | Yesterday up to the same time, for live Sendlo data. Google uses its latest available day and the day before |
| Last 7 or 30 days | The 7 or 30 days before |
| This month | **The same days of last month**, marked "month to date" |
| Custom | The same number of days just before |
| Year over year | The same dates last year, only when that whole period is available |

- Google ranges end at `data_through`, not today, and both sides are shortened equally.
- When the previous month is shorter (30 March and February), it uses the whole shorter month and says so.
- From 0 to a positive number: "New", with the difference but no percentage. From 0 to 0: "No change". Previous period
  missing: "Not enough history".
- 400 days is enough for a year-over-year view of up to 30 days. Longer ranges need a longer request, to be tested.
- Rates show the change in percentage points. Averages are recalculated from the underlying counts, never averaged
  across days or locations.
- **Time zone:** Google days are used as given. Reviews, posts and QR data use the location's time zone, or
  Asia/Kolkata if none is set. Instagram automation is stored in UTC days and is labelled so.

---

## 10. Multiple locations

- Individual, combined and side-by-side views for every enabled location, across all of the owner's Google accounts.
- The combined view states coverage, for example "2 of 3 locations". A location without data is named, not counted as 0.
- Combined impressions carry the note that one person may be counted at several locations.
- QR results join a Google location only after the owner links them. The app may suggest a match but never saves one by
  itself. Unlinked campaigns appear under "Not linked to a Google location".

---

## 11. Security and tenant isolation

| Risk | Control |
|---|---|
| Reading another owner's location | Every query joins location → account → the signed-in user. An unknown or foreign ID returns 404 |
| Combined totals including foreign rows | Location IDs are resolved from the user on the server, never from a client list |
| Google account moved to another Sendlo user | Cached performance is deleted in the same transaction as the move, and the worker rechecks the owner before saving |
| A linked `gmb_location_id` belonging to someone else | It is only a label in review-service. gmb-service checks ownership on every read |
| Google content kept over 30 days | `expires_at`, hidden on read when expired, plus a cleanup sweep |
| Tokens or business data in logs | Existing log privacy rules; only counts and internal IDs are logged |
| Heavy queries | Range limit, rate limit, indexes on location + date |

---

## 12. Dashboard design

Both apps use the same sections. Web replaces the current `/analytics` tabs. Mobile replaces the Analytics tab content.

```
Analytics              [All locations v]  [Last 30 days v]  [vs previous 30 days v]
Google data to 18 Dec, synced today 09:40. Sendlo data live.
Overview | Google | Reviews | Posts | QR | Engagement | Automation | Growth
--------------------------------------------------------------------------------
 Profile impressions  Google          Customer actions  Google
 12,480   +18% (+1,904)               412   +6%
 [ trend: this period, previous period as a dashed line ]
                                      Calls 84 · Directions 143 · Website 185
--------------------------------------------------------------------------------
 New reviews   Response rate   Posts published   QR opens
 38            92%             12                 57
--------------------------------------------------------------------------------
 Needs attention
 · 6 reviews have no reply at Branch 2                      [Open reviews]
 · Website clicks fell 12% while calls rose 9%              [See details]
```
*(Numbers are examples.)*

- Overview has two main cards, four small cards, one trend chart and up to three insights. Detail lives in the sections.
- "Customer actions" adds only Google calls, directions and website clicks, with the parts always shown. Google and
  Sendlo numbers are never added together.
- Every card carries its source. Every chart has a text summary for screen readers. Colour is never the only signal.
- Separate designs for loading, empty, not connected, reconnect needed, first sync pending, partial and error.
- Engagement shows only connected sources. Anything not instrumented is left out, not shown as 0.
- Mobile needs `react-native-svg` for line charts (D4).

### Insights

Fixed rules, no AI. Each carries its metric, both values and both date ranges, and links to the source section.
Examples: impressions changed by 10% or more, response rate fell by 5 points or more, unanswered reviews by location,
best QR campaign, calls and website clicks moving in opposite directions. Rules need a minimum volume (for example 50
impressions or 10 sessions) so that 1 → 2 isn't reported as "+100%". The wording never claims a cause.

---

## 13. Phases and tests

| Phase | Work | Finished when |
|---|---|---|
| A | Branches, shared comparison module | Unit tests for every rule in section 9 pass |
| B | Google performance tables, worker, F1 and F2 | Sync, retry, expiry and ownership tests pass; migration goes up and down on a disposable database |
| C | GMB endpoints | Contract and isolation tests pass |
| D | QR summary, location link, optional source; automation summary | Same |
| E | Insights | Every rule tested at and around its threshold |
| F | Web dashboard | Unit, accessibility and screenshot tests at phone, tablet and desktop widths |
| G | Mobile dashboard | Jest, typecheck and lint pass; checked on a small and a large phone |
| H | Full test suites, documentation, release runbook | Results reported, including known failures that already exist |

Tests cover all the cases in the task brief: paging, token refresh, quota errors, missing metrics, date limits, time
zones, repeated syncs, isolation, several locations, month over month, zero previous values, empty data, partial
connection, expired access, responsive layouts and regressions in reviews, posts and QR.

**Working copies.** `sendlo-mobile` has uncommitted GMB photo work in 11 files, including the Home screen. Mobile work
will use a separate Git worktree from `origin/main`, so those files aren't touched. Proposed branch name in all three
repositories: `feature/business-analytics`. Commits, pushes, migrations and deployment each wait for approval.

**Release order, later:** gmb and review migrations → backend services with the flag off → new worker → flag on →
check one location against Google's own dashboard → web → mobile.

---

## 14. Decisions needed

| # | Question | Recommendation |
|---|---|---|
| D1 | Google says stored content "cannot be manipulated or aggregated in any way". Totals, percentages and combined locations are calculations on that content. Is this acceptable? | Store only raw daily values for up to 30 days, calculate when shown, never store the results. The GMB audit already in production does similar calculations. This lowers the risk but doesn't remove it, so a legal check is advisable |
| D2 | May owners link each QR location to a Google location? | Yes. Without it, QR results can't be part of a per-location view |
| D3 | Should the QR carry a marker (`?s=qr`) so scans can be told apart from link opens? | Yes for newly downloaded QRs. Printed ones keep working and count as "source not recorded". The collector website is **not in these three repositories** and would need a small change to pass the marker on |
| D4 | Add `react-native-svg` to the mobile app? | Yes. It needs a new store build, which any mobile change needs already |
| D5 | Replace the current `/analytics` page, moving its Instagram data into Automation and Engagement? | Yes. The old API stays for app versions already installed |

**Left out unless requested:** Instagram reach (needs Meta review), WhatsApp analytics (no accounts connected), call
tracking and website enquiries (nothing records them), export and email reports.

## 15. Open items and blockers

- **Nothing blocks development** except approval of this plan and D1.
- **Before release:** the owner confirms the OAuth app is published and reads the Performance API quota in the Console.
- **Not verified:** Google history beyond 400 days, whether messaging and menu metrics return data for these locations,
  how the collector website starts a session (production shows 14 page opens and 14 sessions, so probably on page load),
  and why Instagram events stopped on 2026-08-31.

## Sources

Google: [policies](https://developers.google.com/my-business/content/policies),
[DailyMetric](https://developers.google.com/my-business/reference/performance/rest/v1/DailyMetric),
[daily metrics method](https://developers.google.com/my-business/reference/performance/rest/v1/locations/fetchMultiDailyMetricsTimeSeries),
[search keywords](https://developers.google.com/my-business/reference/performance/rest/v1/locations.searchkeywords.impressions.monthly/list),
[limits](https://developers.google.com/my-business/content/limits),
[access requirements](https://developers.google.com/my-business/content/prereqs),
[sunset dates](https://developers.google.com/my-business/content/sunset-dates).
