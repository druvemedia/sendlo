# 16. Business analytics (Google, reviews, posts, QR campaigns, automation)

The data behind the Analytics screens (website `/analytics`, mobile Analytics tab). Three services each report **their own**
data; the client shows the sections side by side and never adds numbers from different services.

> **Status:** built on `feature/business-analytics` (Task 16), not deployed. The Google figures also need
> `GMB_ANALYTICS_ENABLED` on. Background and decisions: [audit](../analytics/UNIFIED_BUSINESS_ANALYTICS_AUDIT.md).

All endpoints need the creator's Bearer token, answer in the usual envelope and only cover the signed-in user's data. None of
them calls Google or Meta.

| Endpoint (below `/api/v1`) | Service | `data` |
|---|---|---|
| `GET /gmb/analytics/locations` | gmb | `accounts{total,connected}`, `disabled_locations`, `google_performance_enabled`, `locations[]` |
| `GET /gmb/analytics/performance` | gmb | `metrics{}`, `coverage`, `data_through`, `notes[]` |
| `GET /gmb/analytics/keywords` | gmb | `state`, `month`, `available_months[]`, `total`, `keywords[]`, `locations_included`, `locations_total` |
| `GET /gmb/analytics/reviews` | gmb | `metrics{}`, `totals`, `distribution`, `unanswered` |
| `GET /gmb/analytics/posts` | gmb | `metrics{}`, `scheduled{count,next_at}`, `last_published_at`, `per_post_metrics` (always `not_reported`) |
| `GET /gmb/analytics/automation` | gmb | `metrics{}`, `active_post_series`, `locations[{reply_mode,post_mode}]` |
| `GET /gmb/analytics/compare-locations` | gmb | `locations[{location, metrics{}, unanswered_reviews}]`, `coverage`, `data_through` |
| `GET /gmb/analytics/insights` | gmb | `insights[]`, most urgent first |
| `GET /review/analytics/summary` | review | `time_zone`, `metrics{}`, `sources`, `campaigns[]`, `top_campaign`, `google_posting_known` (always `false`) |
| `PUT /review/locations/{id}/google-location` | review | the updated location |
| `GET /analytics/automation-summary` | analytics | `time_zone` (`UTC`), `data_through`, `recorded_since`, `last_activity_on`, `metrics{}` |

## Parameters

| Parameter | Values | Applies to |
|---|---|---|
| `period` | `today`, `yesterday`, `last_7_days`, `last_30_days` (default), `this_month`, `last_month`, `custom` | every `GET` except locations and keywords |
| `date_from`, `date_to` | `YYYY-MM-DD`, both required with `custom`, at most 366 days | as above |
| `compare` | `previous` (default) or `year` | as above |
| `location_id` | one enabled Google location; leave out for all | gmb endpoints except locations and compare-locations |
| `month`, `limit` | `YYYY-MM` (default: latest), 1-100 (default 20) | keywords |
| `gmb_location_id` | only campaigns of places linked to this Google location | review summary |
| `time_zone` | IANA name, default `Asia/Kolkata` | review summary |

`404`: unknown, not enabled or someone else's `location_id` (they can't be told apart). `422`: invalid dates or period.
`429`: more than `GMB_ANALYTICS_RATE_LIMIT_PER_MINUTE` (120) gmb requests in a minute.

**Google profile figures switched off** (`GMB_ANALYTICS_ENABLED` false): `google_performance_enabled` is `false` and every
location's `performance` is `unavailable` with reason `feature_disabled`; performance and keywords then only say
`unavailable`. Reviews, posts, automation, insights and the review summary work as usual. The website and the app ask
for neither performance nor keywords then, leave out the Google profile figures and say once that they aren't switched
on yet, instead of "no data for these dates" on every card.

## A metric

Every figure in `metrics` has this shape:

```json
{
  "metric": "impressions", "source": "google", "unit": "count", "state": "partial",
  "current": 4771, "previous": 4251, "difference": 520, "change_pct": 12.2, "change_state": "up",
  "period": {"from": "2026-11-22", "to": "2026-12-18", "partial": true},
  "compared": {"from": "2026-10-23", "to": "2026-11-18", "partial": false},
  "note": "data_delay", "data_through": "2026-12-18", "synced_at": "2026-12-21T01:00:00Z",
  "trend": [{"date": "2026-11-22", "value": 200}], "compared_trend": [{"date": "2026-10-23", "value": 143}]
}
```

**`current: null` never means 0.** `state` says why there is no number; `trend[].value: null` is a day without data and is
drawn as a gap.

| `state` | Meaning | `current` |
|---|---|---|
| `ok` | Complete | number |
| `partial` | Some days or locations are missing | number |
| `not_reported` | Google has never sent this figure for the business | null |
| `not_connected` | Nothing is connected or set up | null |
| `reconnect_required` | Sendlo lost access to the Google account | null |
| `not_synced_yet` | The first sync hasn't finished | null |
| `unavailable` | No data for these dates, or the feature is off | null |

| `change_state` | Show |
|---|---|
| `up`, `down` | `count`: `change_pct`. `percent`: `difference` in points. `rating`, `minutes`: `difference` |
| `no_change` | No change (also from 0 to 0) |
| `new` | The earlier period was 0: "New" and `difference`, never a percentage |
| `not_enough_history` | The earlier period isn't fully known; `previous` is null |
| `unavailable` | Nothing to compare |

| `note` | Meaning |
|---|---|
| `same_time_yesterday` | Today, compared with yesterday up to the same time |
| `latest_available_day` | The source has no figure for the day asked for; `period` is its latest day |
| `month_to_date` | Compared with the same days of the month before |
| `shorter_previous_month` | The month before is shorter and is compared in full |
| `data_delay` | Google is a few days behind; both periods stop at `data_through` |

Always show the dates from `period` and `compared`, not ones worked out in the client.

## Metrics

| Block | Keys | `source` |
|---|---|---|
| performance | `impressions`, `impressions_search`, `impressions_maps`, `impressions_mobile`, `impressions_desktop`, `customer_actions` (calls + directions + website clicks), `call_clicks`, `direction_requests`, `website_clicks`, `bookings`, `menu_clicks`, `message_clicks` | `google` |
| reviews | `new_reviews`, `average_rating_new`, `response_rate`, `median_response_minutes` (approximate) | `google` |
| posts | `posts_published`, `posts_failed`, `publish_success_rate` | `sendlo` |
| gmb automation | `auto_replies_published`, `approved_replies_published`, `auto_replies_failed`, `auto_posts_published` | `sendlo` |
| compare-locations | `impressions`, `customer_actions`, `call_clicks`, `direction_requests`, `website_clicks`, `new_reviews`, `response_rate`, `posts_published` | mixed |
| review summary | `opens`, `ratings_given`, `reviews_generated`, `continued_to_google`, `continue_rate` | `sendlo` |
| automation-summary | `automations_run`, `messages_sent`, `workflows_completed`, `workflows_failed`, `completion_rate`, `followers` | `instagram` |

- **Impressions** count a person once per day and location. Adding days or locations doesn't give unique people.
- **Calls** are taps on the call button, not completed calls. Google reports nothing about single posts.
- **Reviews.** `totals` are Google's own total and average. `distribution` covers the reviews Sendlo has read; say so when
  `complete` is `false`. `unanswered` ignores the chosen dates. A location whose reviews can no longer be read is left out of
  the figures for newer dates instead of counting as 0.
- **Keywords.** `fewer_than` replaces `impressions` for rare searches ("under 15"). Never show it as a number.
- **Coverage.** `coverage{included,total,missing[]}` names the locations a combined Google figure doesn't include.
- **Insights** are fixed rules on the same figures: `code`, `severity` (`attention`, `info`, `positive`), `title`, `detail`,
  `section`, `location_id`, and the values and dates behind them. They state what changed, never why.

## QR campaigns

- `sources{qr,link,not_recorded}` says how the page was opened; null without a campaign. New QR codes contain
  `…/r/{token}?s=qr`. Older codes keep working and count as `not_recorded`, and so does everything until the collector website
  passes the marker on ([change for the collector website](../analytics/COLLECTOR_QR_SOURCE_CHANGE.md)).
- `continued_to_google` is the last step Sendlo can see. Whether the customer posted a review isn't known.
- **Linking.** `PUT /review/locations/{id}/google-location` with `{"gmb_location_id": "<id>"}` or `null` to remove the link.
  Both locations must belong to the caller: otherwise `404`. `502`: gmb-service couldn't confirm it, and nothing was changed.
  The client may suggest a match by name, but only the owner's own choice may save it.

## Instagram automation

Days are UTC and only finished days are counted, so `today` returns the latest finished day (`latest_available_day`).
`last_activity_on` is the last day anything ran: with 0 runs, show it ("No automation has run since 31 Aug").

## Rules for clients

1. Show the source on every card and never combine sources.
2. Google's figures may be shown but **not stored**: keep these answers in memory only (the mobile app leaves the
   `business-analytics` queries out of its saved cache).
3. Load sections separately, so one failing service leaves the others in place.
4. When the location changes, don't keep the previous location's figures on screen while loading.

The older endpoints (`/analytics/*`, `/review/analytics/*`) are unchanged.
