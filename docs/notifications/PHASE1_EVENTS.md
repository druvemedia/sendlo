# Unified Notifications Phase 1: event integration

> 2026-12-22. Merged to `main` as PR #4 (`e522d2e`). Not deployed. Migrations not applied to any
> shared database. Phase 1.1 (monitoring and these corrections): branch
> `feature/unified-notifications-phase1-1`, not deployed.
>
> **The 17 Phase 1 rules are seeded disabled.** Running the migrations and deploying the code
> sends nothing new. Each rule notifies only after an authorized administrator enables it, one at
> a time, once it is approved (see [Activation](#activation)). Phase 0's 4 rules are unaffected.
>
> 2026-12-23: `subscription_past_due` (renewal due and unpaid) added on branch
> `feature/notifications-subscription-past-due`. It has **no seeded rule or template**: nothing
> sends until an administrator creates them, disabled, and then enables the rule
> ([steps](#subscription_past_due-not-seeded)).

Phase 1 connects existing domain events to notification-service's rules engine. It adds no
client UI, no push provider work, no Web Push and no preference UI or schema. Retention stays off.

The table below says what each rule does **once enabled**. Until then its events are still
produced and consumed, but they create no delivery and no notification. (The Instagram connection
condition below is still recorded, so enabling that rule later does not announce a condition that
was already open.)

## What notifies, and from where

| Notification key | Event (producer) | Recipient | Channels (M = mandatory, O = optional) | Burst control |
|---|---|---|---|---|
| `gmb_review_received` | `gmb.review.discovered` (gmb-service `review-sync-worker`) | location's account owner (`user_id` on the event) | IN_APP O, PUSH O | 1 per location per UTC hour of Google's create time |
| `gmb_reply_published` | `gmb.reply.published` (gmb-service, **new**, via outbox) | location's account owner | IN_APP O, PUSH O; only `origin = AUTOMATION` | 1 per location per hour |
| `gmb_post_published` | `gmb.post.published` (gmb-service `gmb-post-schedule-worker`, **new**, via outbox) | user who scheduled it, while still the owner | IN_APP O, PUSH O | 1 per location per hour |
| `gmb_post_failed` | `gmb.post.failed` (same; outcomes FAILED, UNKNOWN, MISSED) | same | IN_APP O, PUSH O, EMAIL O | 1 per location per hour |
| `gmb_connection_lost` | `gmb.status.changed` with `connected = false` (gmb-service) | account owner | IN_APP O, PUSH O, EMAIL O | 1 per Google account per UTC day |
| `review_private_feedback_received` (Phase 1B, not seeded) | `review.private_feedback_submitted` v2 (review-service outbox) | the business owner (`user_id` on the event) | IN_APP O (proposed) | 1 per feedback record |
| `review_private_feedback_email` (Phase 1B, not seeded) | `review.private_feedback_submitted` v2 (same event, second rule) | the business owner | EMAIL O (proposed) | 1 per business per UTC hour |
| `review_collected` (Phase 1B, not seeded) | `review.review_collected` v2 (review-service outbox) | the business owner | IN_APP O, EMAIL O (proposed) | 1 per business per UTC hour |
| `instagram_connected` | `instagram_account.connected` (instagram-service OAuth) | creator | IN_APP O | event id |
| `instagram_connection_lost` | `instagram_status.changed`, `reason = token_refresh_failed` (instagram-service `token-refresh-worker`) | creator | IN_APP O, PUSH O, EMAIL O | once per unresolved condition (below) |
| `instagram_disconnected` | `instagram_status.changed`, `reason = user_disconnected` | creator | IN_APP O | event id |
| `account_security_alert` | `auth.security_event`, actions PHONE_CHANGED, EMAIL_CHANGED, SESSIONS_REVOKED, GOOGLE_LINKED, GOOGLE_UNLINKED (auth-service) | the account's user | IN_APP M, PUSH M (no email: auth-service already emails these) | 1 per action per 10 minutes |
| `payment_succeeded` | `payment.succeeded`, one-time purchases only (`subscription_id` empty) | payer | IN_APP O | event id |
| `payment_failed` | `payment.failed` (one-time checkout path) | payer | IN_APP O | 1 per payment (or order) |
| `payment_refunded` | `payment.refunded` | payer | IN_APP O, EMAIL M | event id |
| `subscription_activated` | `subscription.activated` | subscriber | IN_APP O | event id |
| `subscription_renewed` | `subscription.renewed` | subscriber | IN_APP O | event id |
| `subscription_cancelled` | `subscription.cancelled`, only from ACTIVE / TRIAL / PAST_DUE | subscriber | IN_APP O, EMAIL O | event id |
| `subscription_expired` | `subscription.expired`, only from ACTIVE / TRIAL / PAST_DUE | subscriber | IN_APP M, EMAIL M, PUSH O | event id |
| `subscription_past_due` (not seeded) | `subscription.past_due` (payment-service, **new**): AUTO `subscription.pending` webhook (a renewal charge failed) or MANUAL period ended unpaid; only from ACTIVE / TRIAL; never for a subscription set to end at period end | subscriber | IN_APP M, EMAIL M, PUSH O (proposed) | 1 per subscription per billing period |
| `trial_started` | `trial.started` | subscriber | IN_APP O | event id |

Optional channels follow each user's existing per-channel preferences (Phase 0). Mandatory ones
ignore them. Template variables are ids, fixed wording, formatted amounts (paise to `₹1,999.00`)
and dates: never review, reply, post or provider text. The allowlist per key is in
`notification-service/app/core/variable_allowlist.py`.

## Rules the code enforces (not admin-editable)

`notification-service/app/services/event_notifications.py` (`EVENT_GATES`). An event failing its gate
creates nothing, whatever rules exist.

- **New Google review:** `is_new` true, `initial_sync` false, and Google's create time within the last
  7 days. A location's first sync (`last_review_sync_at` empty) is a backfill: nothing notifies. An
  edited review (`is_new` false) never notifies. Events from images before Phase 1 carry no
  `initial_sync` and are treated as backfill.
- **Scheduled posts:** only `trigger = SCHEDULED`. Publish-now is the owner's own action and has no event.
- **Instagram status:** only real changes (`oauth_connected`, `user_disconnected`, `token_refresh_failed`,
  `token_refreshed`) with an account id. `rebuild` (an operational replay) never notifies.
- **Security:** the five actions above. LOGIN_FAILED is excluded (anyone with a phone number can trigger it).
- **Payments:** a subscription's own payment is announced by `subscription.activated` / `renewed`, so
  `payment.succeeded` notifies only for one-time purchases. A checkout abandoned while PENDING also
  publishes `subscription.expired` / `cancelled`; those notify only when the plan was actually held.
  `subscription.past_due` notifies only when the plan was ACTIVE or TRIAL. Its text says how much is due
  and the date access ends (`grace_until`, the same deadline the entitlement uses), or "now" when there is
  no deadline.

## One notification per unresolved condition

`notification.notification_condition_states` stores, per (user, condition, subject), whether the
condition is active. `instagram_connection_lost` is sent only on the change from resolved to active
(subject = the Instagram account id). A later `token_refreshed`, `oauth_connected` or
`user_disconnected` resolves it; repeated failures in between send nothing. Events older than the last
one applied are ignored, so redelivery out of order cannot reopen a condition. Rows are deleted by the
account-deletion purge (`notification_condition_states_deleted` in its result).

## Deduplication and burst control

The burst key replaces the event id as the delivery's `triggering_event_id`, so Phase 0's unique
indexes (event, key, channel, recipient; per device for push) let only the first event in a window
through. Redelivery of the same event, a gmb sync transaction that rolled back and rediscovered the same
review under a new event id, and a burst of reviews in one hour all produce one notification per
channel. Windows are fixed UTC buckets.

`workflow_failed` (Phase 0 key) now uses the same mechanism: at most one per automation per hour.
`subscription_past_due` is keyed on the subscription and its `current_period_end`: a redelivery, or the
same transition published again after a payment-service worker pass was retried, is one notification;
the next billing period notifies again.

High-volume events (`comment.received`, `automation.matched`, `dm.sent`, `public_reply.sent`,
`instagram_message.received`) are not bound by the consumer at all. There is no per-event notification
for them and no digest yet.

## gmb-service outbox

The gmb API and its workers hold no RabbitMQ connection, and an outcome must not be announced unless
its own transaction commits. So:

- the reply confirmation (`GmbReplyGenerationService._mark_published`) and each terminal schedule
  outcome (`GmbPostScheduleService._finish`, `mark_overdue`) insert a row into `gmb.gmb_event_outbox`
  in the same transaction;
- the new `gmb-event-publisher` worker (`app/workers/gmb_event_publisher.py`) drains PENDING rows onto
  `sendlo.events`, keeping the stored `event_id`; publish errors retry with capped backoff, then FAILED;
- PUBLISHED rows are deleted after `GMB_EVENT_OUTBOX_RETENTION_DAYS`; the account-deletion purge deletes
  a user's rows;
- Phase 1.1: its health is reported on `/gmb/health` and an internal endpoint (see
  [Monitoring](#monitoring-gmb-outbox-and-publisher)).

Rows hold identifiers only. A schedule outcome is announced only to the user who scheduled it, and only
while they still own the location's Google account (the XS-01 rule); a CANCELLED outcome is never
announced.

## Not implemented in Phase 1, and why

| Item | Reason |
|---|---|
| Trial ended without conversion | `trial.ended` is never published with `converted = false` today |
| `payment.dispute_created` | an admin and finance concern, not a user notification |
| `subscription.created` (PENDING) | a checkout that has not completed is not news to the user |
| `workflow.completed` | duplicates `workflow_step.failed` for failures and is noise for successes |
| Comments, DMs, automation matches | high volume; a digest needs its own design and approval |
| Owner-published replies, publish-now posts | the owner did it themselves |
| GMB reply publish failures | the owner sees the failure in the request that caused it |
| Welcome (`user.registered`) | onboarding content is a product decision |

(`review.private_feedback_submitted` was listed here until Phase 1B added the owner to the event: see the next
section.)

## Phase 1B: review owner notifications

> 2026-12-23, branch `feature/notifications-review-owner`; private feedback split into two rules on
> `feature/notifications-private-feedback-split`. Not deployed. No migration.

Two Review Collector outcomes notify the business owner. The other 13 `review.*` events (funnel steps, AI
generation, copy and redirect beacons, questionnaire publishing) stay unbound.

| Notification key | Event | Channel | Link (website) |
|---|---|---|---|
| `review_private_feedback_received` | `review.private_feedback_submitted` (1 to 3 stars, private route) | IN_APP | `/reviews?business={{business_id}}&section=inbox&inboxTab=feedback` |
| `review_private_feedback_email` | the same event (a second, independent rule) | EMAIL | the same link |
| `review_collected` | `review.review_collected` (4 to 5 stars, customer wrote their review) | IN_APP, EMAIL | `/reviews?business={{business_id}}&section=inbox&inboxTab=reviews` |

**Owner.** Both events are now version 2 and carry `user_id`: the owner of the business
(`review.businesses.user_id`, the same column every owner endpoint checks with `get_owned`). review-service
resolves it from the business the campaign belongs to (campaign, then location, then business), in the
transaction that stores the feedback or review, never from the request. The customer is anonymous and is never
the recipient. `user_id` is optional in the contract only so that version 1 rows already in the review outbox
still publish; such an event names no owner and notifies nobody.

**Privacy.** The events carry no feedback text, no customer words and nothing about the customer (ids, the
rating, lengths and counts only). Template variables are the business id and the star rating, nothing else; the
hourly private-feedback email may use the business id only, so it can never show a rating. The allowlist refuses
any other variable. (The delivery row of every channel stores what the event supplied, the business id and the
rating, as it does for every rule on one event; only the template decides what is shown.) The notification says
that something arrived and links to the inbox; the feedback itself is only shown there, after the website and
review-service's API check that the signed-in user owns that business (the inbox API answers 404 otherwise). A
wrong `business_id` in a link therefore shows nothing that belongs to someone else.

**Rules the code enforces** (`EVENT_GATES`): `business_id` must be a UUID (it goes into the link) and the rating
must be 1 to 5; for private feedback, `private_feedback_id` must be a UUID too (the in-app key is built from
it). The rules engine already skips an event with no owner or a malformed one (logged as
`rules_engine_service.malformed_user_id`).

**Burst control, private feedback.** Two rules on `review.private_feedback_submitted`, each with its own key
(`COLLAPSE_KEYS`), so neither channel limits the other:

- In-app (`review_private_feedback_received`): one per feedback record, keyed on `private_feedback_id`. Three
  submissions in one hour are three notifications, each with its own rating. A redelivery, an outbox retry, or
  the same record published again under a new event id is still one.
- Email (`review_private_feedback_email`): at most one per business per UTC hour of the submission (`occurred_at`,
  set when review-service enqueues the event and kept on every outbox retry). It names no rating and says that
  the inbox lists every submission. An owner with two businesses can get one per business per hour. Concurrent
  consumers cannot both send it: the delivery table's unique index on (key, channel, recipient, collapse key)
  lets one insert win.

**Burst control, collected reviews** (unchanged). One notification per business per UTC hour of the submission,
in-app and email alike. A redelivery, an outbox retry and a busy hour are one notification; the inbox lists
every review.

**Channels.** In-app and email, both optional (they follow the owner's channel preferences; switching email off
leaves in-app on, and the other way round). No push: the mobile app has no review inbox to open. The mobile
Activity feed ignores the website link.

### Activation (not seeded)

Added without a migration, so there are no fixed ids. Create each through admin-service (permission
`notifications.write`) with the payloads in
[`activation/review_private_feedback_received.json`](activation/review_private_feedback_received.json) (in-app),
[`activation/review_private_feedback_email.json`](activation/review_private_feedback_email.json) (hourly email)
and [`activation/review_collected.json`](activation/review_collected.json). Each file is one rule and its
templates; the two private-feedback rules are independent and can be enabled, or left off, separately. The
tests load these files.

1. For each entry in `templates`: `POST /api/v1/admin/notifications/templates` with `notification_key`,
   `channel`, `name`, `category` (`PRODUCT`) and `preference_tier`; then
   `POST .../templates/{template_id}/versions` with `{"content": <content>}`; then
   `POST .../templates/{template_id}/versions/{version_id}/publish`.
2. `POST /api/v1/admin/notifications/rules` with the `rule` object **as written**. It says
   `"enabled": false`; the endpoint's own default is enabled, so never leave that field out.
3. Enable only after: product approval of the wording; a privacy review of notifying on private feedback;
   SMTP configured for notification-service (EMAIL channel); and the producer (review-service) and consumer
   (notification-service) both deployed with this change. Then `PATCH .../rules/{rule_id}` with
   `{"enabled": true}`, one rule at a time.

If the earlier combined `review_private_feedback_received` payload (in-app and email in one rule) was ever
created anywhere, change that rule's channels to `["IN_APP"]` (or delete it and its email template) before
creating `review_private_feedback_email`; otherwise the owner gets two emails. No migration seeds these keys and
Phase 1B is not deployed, so this matters only where someone created the earlier payload by hand.

Rollout order: shared-lib consumers (notification-service) before or with review-service. An older
notification-service ignores the new field; an older review-service keeps publishing version 1 events, which
notify nobody.

## Rollout

1. Apply migrations before deploying code: gmb `e3f7a9c1b5d2` (outbox table; reply and schedule
   transactions fail without it) and notification `d3e8b1f5a7c4` (condition-state table, 17 rules
   **seeded disabled**, 31 templates).
2. Deploy shared-lib consumers (notification-service) before or with the producers. New event fields
   are optional, so old consumers ignore them.
3. Start `gmb-event-publisher`, then check [Monitoring](#monitoring-gmb-outbox-and-publisher)
   (`outbox_publishing` healthy; the internal report shows the publisher `running`).
4. Nothing new is sent yet. Activation is a separate, later step per rule (next section).

Phase 1.1 adds no migration. Its settings all have defaults (`gmb-service/.env.example`).

Downgrade of `d3e8b1f5a7c4` removes the rules, then any template or version no delivery used, then the
table. Production queue `gmb_review_discovered_events` has no consumer today (pre-existing); the new
notification consumer binding is a separate queue.

## Activation

Migrations and deploys never enable a Phase 1 rule, and nothing in Phase 1 enables one
automatically. Each rule is enabled on purpose by an administrator with the `notifications.write`
permission, after the approvals below, **one rule at a time**. Never enable them all at once, and
never by a database update.

### Rule ids

Fixed ids (uuid5), the same in every environment:

| Rule (`notification_key`) | Rule id |
|---|---|
| `gmb_review_received` | `dc363417-3445-59bb-8972-3704c799cc24` |
| `gmb_reply_published` | `d799f75d-3f7a-51a3-9276-1cb82112279e` |
| `gmb_post_published` | `33d3e01b-93f5-5d30-a169-7147d746445c` |
| `gmb_post_failed` | `8ead5be8-c644-54a0-a7c7-59d8d4b51608` |
| `gmb_connection_lost` | `4f944bf5-4160-546f-8157-cb2a74a52563` |
| `instagram_connected` | `1b187b9c-b979-5434-b6dc-bfd20a7aa238` |
| `instagram_connection_lost` | `da2f950a-8f88-5320-8424-b4e62dafe864` |
| `instagram_disconnected` | `56ebd0d1-2cc8-5074-a052-050cc77e5f46` |
| `account_security_alert` | `9f44c711-79f8-51e3-b6ca-3f4cbbda31d8` |
| `payment_succeeded` | `1be59f62-f6b7-587e-85ef-416f69fc493c` |
| `payment_failed` | `0949ef7c-9446-5c05-8c91-c792d47e9e38` |
| `payment_refunded` | `4826961c-5b39-5124-a66d-c3db7879603f` |
| `subscription_activated` | `61c5a17c-a742-59fd-bffc-0e2de725c750` |
| `subscription_renewed` | `1ab19441-17dc-552c-bf82-40e0c5922e78` |
| `subscription_cancelled` | `af2d3869-16f0-58ec-acac-0917c5573130` |
| `subscription_expired` | `dabe004a-2d55-5bb7-9d50-6ad14f39ca5f` |
| `trial_started` | `936ba43d-75f2-56aa-9fc9-f382f30a083c` |

### `subscription_past_due` (not seeded)

Added after Phase 1 without a migration, so it has no fixed id: create it through admin-service
(permission `notifications.write`) with the payloads in
[`activation/subscription_past_due.json`](activation/subscription_past_due.json). The tests load that file,
so its templates are checked against the variables the event supplies and against the safe-link rules.

1. For each entry in `templates`: `POST /api/v1/admin/notifications/templates` with `notification_key`,
   `channel`, `name`, `category` (`BILLING`) and `preference_tier`; then
   `POST .../templates/{template_id}/versions` with `{"content": <content>}`; then
   `POST .../templates/{template_id}/versions/{version_id}/publish`.
2. `POST /api/v1/admin/notifications/rules` with the `rule` object **as written**. It says
   `"enabled": false`; the endpoint's own default is enabled, so never leave that field out.
3. Get the approvals in the next section, then enable it like any other rule (`PATCH .../rules/{rule_id}`,
   the id returned by step 2).

### Inspect before enabling

Through admin-service (permission `notifications.read`; read-only):

- `GET /api/v1/admin/notifications/rules?enabled=false` lists the disabled rules;
  `?enabled=true` lists what is live (expect only Phase 0's 4 rules until the first activation).
- `GET /api/v1/admin/notifications/rules/{rule_id}` shows one rule: `enabled`, `channels`,
  `condition`, `updated_by`.

Or, with approved read-only access to the `notification` schema:

```sql
SELECT id, notification_key, enabled, channels, updated_by, updated_at
FROM notification.notification_rules
ORDER BY enabled DESC, notification_key;
```

Right after the migration: 17 Phase 1 rows with `enabled = false`, plus Phase 0's 4 unchanged.

### Approvals needed first

| What | Needs | Why |
|---|---|---|
| Every rule | Product approval of the rule and of its template wording (`d3e8b1f5a7c4` seeds 31 templates) | The wording is seeded, not reviewed. `gmb_post_failed` shows a generic fallback text for the outcomes `POST_PUBLISH_UNKNOWN`, `SCHEDULE_INTEGRITY`, `POST_TYPE_UNSUPPORTED` and `CLAIM_ABANDONED` |
| `account_security_alert` (IN_APP and PUSH **mandatory**) | Product **and legal** approval | Mandatory channels ignore the user's preferences |
| `payment_refunded` (EMAIL **mandatory**) | Product **and legal** approval | Same |
| `subscription_expired` (IN_APP and EMAIL **mandatory**; PUSH optional) | Product **and legal** approval | Same |
| `subscription_past_due` (IN_APP and EMAIL **mandatory**, as proposed in the activation file; PUSH optional) | Product **and legal** approval of the tiers and wording | Same. Making them optional is a change to `preference_tier` in the file before step 1 |
| Any rule with an EMAIL channel (`gmb_post_failed`, `gmb_connection_lost`, `instagram_connection_lost`, `payment_refunded`, `subscription_cancelled`, `subscription_expired`) | SMTP configured for notification-service (`SMTP_*`, sender address), a separate operations requirement | Without it each email send fails (the default host is `localhost`) |
| Any rule with a PUSH channel (all 5 gmb rules, `instagram_connection_lost`, `account_security_alert`, `subscription_expired`) | APNs / FCM credentials configured (`APNS_*`, `FCM_*`), the mobile app registering device tokens, and push delivery switched on (`NOTIFICATIONS_PUSH_ENABLED`, default off; Phase 2 E1), each a separate requirement | Without credentials push fails as "not configured" (retryable). With the switch off every push is recorded SUPPRESSED and never sent, whatever the credentials. In-app still works |

Enabling a rule turns on **all** of its channels. To start with fewer, change `channels` in the
same approved request; leave it out otherwise (a `channels` value replaces the whole list).

### Enable one rule

1. Check the gmb outbox is healthy if the rule is a gmb one (next section).
2. `PATCH /api/v1/admin/notifications/rules/{rule_id}` with body `{"enabled": true}`, by an
   administrator with `notifications.write`. admin-service writes an audit entry
   (`notification_rule.updated`) and the rule records the acting administrator as `updated_by`.
3. Confirm with `GET .../rules/{rule_id}`, then watch delivery counts, provider failures and the
   consumer DLQ for 24 h before the next rule.

To stop a rule: the same `PATCH` with `{"enabled": false}`. Events already handled keep their
deliveries; new events create nothing.

## Monitoring: gmb outbox and publisher

Phase 1.1, read-only (`gmb-service/app/services/gmb_event_outbox_monitor.py`). It works whether or
not any rule is enabled: the outbox carries the events either way.

### Signals

| Signal | Source | Meaning |
|---|---|---|
| `pending_count`, `oldest_pending_age_seconds` | outbox, partial index `ix_gmb_event_outbox_pending` | Rows not yet published (including ones waiting for a retry) |
| `failed_count`, `failed_recent_count` | outbox (table scan; small table, cached) | Rows that will never publish automatically; recent = within `GMB_EVENT_OUTBOX_FAILED_ALERT_WINDOW_SECONDS` |
| `published_last_hour_count`, `last_published_at` | outbox, partial index `ix_gmb_event_outbox_published_at` | Throughput |
| publisher `state`, `last_successful_pass_at`, `last_failed_pass_at` (+ error type), `last_publish_ok_at`, `last_publish_error_at` (+ error type), `last_reported_at` | Redis key `gmb:event_publisher:status`, written by the publisher every `GMB_EVENT_PUBLISHER_STATUS_INTERVAL_SECONDS` | Whether the publisher is alive and passing, and whether RabbitMQ accepts its publishes |

Error types are exception class names only. No payload, user id, event id, message text, token or
connection detail is stored or returned.

Publisher states: `running` (a pass completed within `GMB_EVENT_PUBLISHER_STALE_SECONDS`),
`stalled` (still reporting but no pass completes, e.g. the database is unreachable),
`not_reporting` (no status, or the last one is older than that: the process is down or never
started), `unknown` (Redis could not be read).

Outbox states: `empty`, `draining` (PENDING rows, all younger than
`GMB_EVENT_OUTBOX_STALE_PENDING_SECONDS`), `backlog` (the oldest is older).

Problems, each of which makes the status `degraded`:

| Problem | Means |
|---|---|
| `publisher_not_reporting` | publisher down (an empty outbox is **not** taken as healthy on its own) |
| `publisher_stalled` | publisher up, passes failing or hanging |
| `publisher_status_unavailable` | Redis unreadable; the outbox half of the report still answers |
| `publish_errors` | PENDING rows exist and the newest publish attempt failed (broker refusing) |
| `pending_backlog` | oldest PENDING row past the threshold |
| `failed_rows` | at least `GMB_EVENT_OUTBOX_FAILED_ALERT_THRESHOLD` rows turned FAILED within the window |
| `outbox_query_failed` | the outbox could not be read |

### Where to read them

- **`GET /gmb/health`** (public): `data.dependencies.outbox_publishing` is `healthy` or
  `unhealthy`, nothing more. Cached for `GMB_EVENT_OUTBOX_HEALTH_CACHE_SECONDS`. Always HTTP 200;
  alert on the value, not the status code.
- **`GET /api/v1/internal/gmb/event-outbox/health`** on gmb-service (internal service credential
  `ADMIN_SERVICE_CREDENTIAL` as a bearer token; no nginx location, so only from inside the Docker
  network): the full report, `status` healthy / degraded / unknown, `problems`, `outbox`,
  `publisher`, `thresholds`. Always 200; a monitoring failure shows in the body. Read the
  credential from the container's environment; never type, paste or print it.

### Settings (gmb-service; defaults in brackets)

`GMB_EVENT_OUTBOX_STALE_PENDING_SECONDS` [1800], `GMB_EVENT_OUTBOX_FAILED_ALERT_THRESHOLD` [1],
`GMB_EVENT_OUTBOX_FAILED_ALERT_WINDOW_SECONDS` [86400], `GMB_EVENT_PUBLISHER_STALE_SECONDS` [120],
`GMB_EVENT_PUBLISHER_STATUS_INTERVAL_SECONDS` [15], `GMB_EVENT_OUTBOX_HEALTH_CACHE_SECONDS` [30].

Monitoring never changes delivery: the publisher records outcomes in memory after each batch
commits and a side task writes them to Redis; any error there is logged
(`gmb_event_publisher.status_write_failed`, error type only) and ignored.

## Recovery runbook: gmb outbox

**Nothing here replays, purges, deletes or edits outbox rows automatically.** Every replay, purge
or manual database change needs separate written approval from the operator responsible for
production, naming the rows (by id) and the reason. Read-only queries need approved read access to
the `gmb` schema, and must never select `payload`, `user_id` or `last_error` (they hold user ids
and broker text).

Delivery facts the steps rely on: the publisher locks rows (`FOR UPDATE SKIP LOCKED`), keeps each
row's stored `event_id` on every attempt, and notification-service deduplicates on it. A publish
error retries after 60 s, doubling to a 1 h cap; the 10th failed attempt (about 4 h after the
first) marks the row FAILED. FAILED rows are never retried or pruned.

### Publisher unavailable (`publisher_not_reporting`, `publisher_stalled`)

1. `docker compose ps gmb-event-publisher`, and its logs: `gmb_event_publisher.started`,
   `gmb_event_publisher.pass_failed` (with `error_type`). The worker heartbeat fails when RabbitMQ is
   disconnected.
2. `stalled` with a database error type: fix database connectivity first; the publisher recovers on
   its own.
3. Down or crash-looping: restart `gmb-event-publisher` under the normal production change rules. A
   restart is safe: PENDING rows wait, nothing is lost, and no row is sent twice by two publishers.
4. Rows written meanwhile publish once it runs again. If the outage made rows FAILED, see below.

### RabbitMQ unavailable (`publish_errors`, `last_publish_error_type` such as `AMQPConnectionError`)

1. Restore the broker. The publisher's connection reconnects by itself; restart it only if the
   heartbeat stays unhealthy after the broker is back.
2. Rows retry on their own schedule, so the backlog clears within up to 1 h of recovery.
3. An outage longer than about 4 h turns the affected rows FAILED. Escalate before that point if
   recovery is not in sight.

### Growing PENDING backlog (`pending_backlog`) with the publisher running

Read-only check of what is waiting:

```sql
SELECT event_name, publish_attempts, count(*) AS rows,
       min(created_at) AS oldest, min(next_retry_at) AS next_retry
FROM gmb.gmb_event_outbox
WHERE status = 'PENDING'
GROUP BY event_name, publish_attempts
ORDER BY oldest;
```

- `publish_attempts` above 0: publishes are failing; treat it as the RabbitMQ case.
- `publish_attempts` 0 and the publisher `running`: throughput or a stuck pass; check the
  publisher logs and `consecutive_failed_passes`. Do not add a second publisher or change batch
  settings without approval.

### FAILED rows (`failed_rows`)

Read-only check:

```sql
SELECT id, event_name, publish_attempts, created_at, updated_at
FROM gmb.gmb_event_outbox
WHERE status = 'FAILED'
ORDER BY updated_at DESC
LIMIT 100;
```

- `publish_attempts` 0 with the publisher's `gmb_event_outbox.unknown_event` or
  `gmb_event_outbox.deserialize_failed` log: the row can never publish (an image mismatch or a bug).
  Do not replay it; escalate.
- `publish_attempts` at the limit: the broker refused for about 4 h. Such a row can be replayed
  only with approval: set it back to `PENDING` with `publish_attempts = 0` and
  `next_retry_at = NULL`, by id. It goes out with its original `event_id`, so a consumer that
  already has it ignores it. Weigh whether a late notice still helps the user: a new-review notice
  is dropped anyway once Google's create time is more than 7 days old. Removing FAILED rows
  instead is a purge and needs the same approval. The account-deletion purge removes a deleted
  user's rows on its own.

### Duplicate delivery investigation

A duplicate here is two notifications for one outcome. The outbox cannot cause one by
re-publishing: a re-sent row keeps its `event_id`, and the consumer dedupes on it (and on the
burst key). So:

1. Find the two deliveries in `notification.notification_deliveries` (approved read access): if
   their `triggering_event_id` differs, two different events were produced.
2. Look for two outbox rows for the same outcome, comparing identifiers only:

   ```sql
   SELECT payload->>'event_id' AS event_id, event_name, status, created_at
   FROM gmb.gmb_event_outbox
   WHERE payload->>'gmb_location_id' = :location_id
   ORDER BY created_at;
   ```

   (Run it for one location id from the delivery. It returns ids and times only.)
3. Two rows mean the producing transaction ran twice. That is a code defect; escalate it with the
   outbox ids and delivery ids. Do not delete either row.

### Escalation

Escalate to the backend owner when: any row is FAILED; a backlog persists more than 1 h with the
publisher `running`; a RabbitMQ outage may exceed 4 h; a duplicate is confirmed; or any replay,
purge or database change seems needed. Include the internal report's JSON (it holds no personal
data) and the row ids, never payloads.
