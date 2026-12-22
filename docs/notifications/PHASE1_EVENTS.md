# Unified Notifications Phase 1: event integration

> 2026-12-22, branch `feature/unified-notifications-phase1` (from `origin/main` `1c158ae`).
> Not deployed. Migrations not applied to any shared database. No flag is needed: the new rules
> only fire once the migrations below have run and the new code is deployed.

Phase 1 connects existing domain events to notification-service's rules engine. It adds no
client UI, no push provider work, no Web Push and no preference UI or schema. Retention stays off.

## What notifies, and from where

| Notification key | Event (producer) | Recipient | Channels (M = mandatory, O = optional) | Burst control |
|---|---|---|---|---|
| `gmb_review_received` | `gmb.review.discovered` (gmb-service `review-sync-worker`) | location's account owner (`user_id` on the event) | IN_APP O, PUSH O | 1 per location per UTC hour of Google's create time |
| `gmb_reply_published` | `gmb.reply.published` (gmb-service, **new**, via outbox) | location's account owner | IN_APP O, PUSH O; only `origin = AUTOMATION` | 1 per location per hour |
| `gmb_post_published` | `gmb.post.published` (gmb-service `gmb-post-schedule-worker`, **new**, via outbox) | user who scheduled it, while still the owner | IN_APP O, PUSH O | 1 per location per hour |
| `gmb_post_failed` | `gmb.post.failed` (same; outcomes FAILED, UNKNOWN, MISSED) | same | IN_APP O, PUSH O, EMAIL O | 1 per location per hour |
| `gmb_connection_lost` | `gmb.status.changed` with `connected = false` (gmb-service) | account owner | IN_APP O, PUSH O, EMAIL O | 1 per Google account per UTC day |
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
  a user's rows.

Rows hold identifiers only. A schedule outcome is announced only to the user who scheduled it, and only
while they still own the location's Google account (the XS-01 rule); a CANCELLED outcome is never
announced.

## Not implemented in Phase 1, and why

| Item | Reason |
|---|---|
| Trial ended without conversion | `trial.ended` is never published with `converted = false` today |
| AUTO renewal payment failure / past due | payment-service publishes only `entitlement.changed` on that path; no event type was invented |
| `payment.dispute_created` | an admin and finance concern, not a user notification |
| `subscription.created` (PENDING) | a checkout that has not completed is not news to the user |
| `workflow.completed` | duplicates `workflow_step.failed` for failures and is noise for successes |
| Comments, DMs, automation matches | high volume; a digest needs its own design and approval |
| `review.private_feedback_submitted` | needs a business to owner lookup that notification-service does not have |
| Owner-published replies, publish-now posts | the owner did it themselves |
| GMB reply publish failures | the owner sees the failure in the request that caused it |
| Welcome (`user.registered`) | onboarding content is a product decision |

## Rollout

1. Apply migrations before deploying code: gmb `e3f7a9c1b5d2` (outbox table; reply and schedule
   transactions fail without it) and notification `d3e8b1f5a7c4` (condition-state table, 17 rules,
   31 templates).
2. Deploy shared-lib consumers (notification-service) before or with the producers. New event fields
   are optional, so old consumers ignore them.
3. Start `gmb-event-publisher`.

Downgrade of `d3e8b1f5a7c4` removes the rules, then any template or version no delivery used, then the
table. Production queue `gmb_review_discovered_events` has no consumer today (pre-existing); the new
notification consumer binding is a separate queue.
