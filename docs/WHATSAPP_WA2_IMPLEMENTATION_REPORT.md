# WhatsApp WA-2: Implementation Report

Date: 2026-12-23 · Branch: `feature/whatsapp-wa2-hardening` · Base: `origin/main` at `9400fe1`
Source of the requirements: [WHATSAPP_BACKEND_COMPLETE_AUDIT.md](WHATSAPP_BACKEND_COMPLETE_AUDIT.md) (finding ids such as I-2 refer to it)

## 1. Executive summary

All P0 and P1 items of WA-2 are implemented and tested on an isolated local branch. Nothing was pushed, merged or
deployed.

- **Inbound messages are no longer lost in an outage.** They are retried, then kept, and can be replayed.
- **Forged webhooks are refused**, also when the app secret is missing. In production the service does not start without real secrets.
- **Meta rate limits are recognised by error code**, so a rate-limited reply is retried instead of failing for good.
- **The migration that blocked production now works** on a database without the `whatsapp` schema.
- **Health checks now tell the truth** about the schema and both workers.

**Four things need the owner:**

1. **Before deploying:** production needs a real `META_APP_SECRET` and a `META_VERIFY_TOKEN` of at least 16 characters. Without them the *whole* webhook-service, including Instagram, will not start when `ENVIRONMENT=production`.
2. **Graph API v21.0 expires on 21 January 2027**, in four weeks ([Meta's version table](https://developers.facebook.com/docs/graph-api/changelog/versions)). WhatsApp uses it by default, and so does instagram-service. The upgrade is in the WA-3 design (§12.9) but should not wait for the rest of WA-3.
3. **Confirm the send limits** (§5): 20 a minute per conversation, 60 a minute per user, 5000 a day per number. These are my proposal.
4. **Decide what happens to messages received while a number is disconnected.** Today they are kept but not delivered.

Not proven here: anything against the real Meta API, a real Redis server, or Docker/CI (§11).

## 2. Git state

| | Start | End |
|---|---|---|
| Worktree | `wt-whatsapp-wa2`, new, clean | same, clean after the final commit |
| Branch | `feature/whatsapp-wa2-hardening` from `9400fe1` | local commits on top, no upstream |
| `origin/main` | `9400fe1` | `9400fe1` (fetched again at the end; no merge conflicts) |

Other worktrees and their uncommitted work were not touched. One of them (`wt-notif-coverage`) has uncommitted changes in
`shared-lib/sendlo_shared/event_bus/`; this branch changes `consumer.py`, `publisher.py` and one docstring in `events.py`
there, so a small conflict in `events.py` is possible.

| Commit | Content |
|---|---|
| `8c7a0ea` | Webhook secrets and signature check |
| `67493d6` | Shared library: opt-in retry and unroutable-publish detection |
| `9faac7b` | Inbound retry and dead-letter replay |
| `f17f0eb` | Routing-cache recovery and requeue of failed events |
| `c9381e1` | Schema creation before Alembic |
| `99b0b06` | Meta error-code classification |
| `c061dba` | Delivery status consistency |
| `a9f4db8` | Send limits |
| `4fbafd8` | Liveness and readiness |
| `bc8a325` | Proxy-trust tests |
| `e48d035` | Documentation |
| `5a5a89a` | No secret values in whatsapp-service start-up errors |

This report is the last commit.

## 3. What changed

### 3.1 Webhook security (P0; S-1, S-8)

- With `ENVIRONMENT=production`, webhook-service refuses to start if `META_APP_SECRET` is empty or a placeholder, or if `META_VERIFY_TOKEN` is a placeholder or shorter than 16 characters. The error names the setting and never shows its value.
- In every environment, an empty secret now fails every signature check. Before, an empty secret produced signatures that anyone could compute.
- The header must be exactly `sha256=` plus 64 hex characters. Signature and verify token are compared in constant time.

### 3.2 Inbound reliability (P0; I-2, I-7)

- When the database or Redis is unavailable, a message waits 5 s, 30 s, 2 min, 10 min, 30 min and 1 h, then goes to the dead-letter queue. Any other error goes there at once.
- The wait happens in RabbitMQ queues, not in the worker, so it survives a restart and does not block other messages. The number of attempts is stored on the message, so the loop always ends.
- `GET /api/v1/internal/whatsapp-inbound-dlq` and `POST …/replay` list and replay dead-lettered events. They need the admin service credential, are not routed by Nginx, record who did it, and only report until `dry_run` is `false`.
- The outbox worker now notices when RabbitMQ accepts a WhatsApp event but no queue exists for it. Before, such an event was marked as published and lost.
- The consumer no longer uses the 7-day Redis "already processed" marker. It was set *before* the work was done, so a crash in between lost the message. The unique `wa_message_id` in the database prevents duplicates.

### 3.3 Routing-cache recovery (P0; I-3, I-4)

- Redis holds a copy of "which account owns this phone number". The inbound consumer now repairs it from PostgreSQL every minute, and a command does it on demand.
- Account changes are saved in PostgreSQL first and copied to Redis after, so Redis can no longer show a change that was rolled back.
- One unreadable Redis entry no longer stops the whole outbox pass.
- `POST /api/v1/internal/events/whatsapp/requeue` puts `FAILED` WhatsApp events back in the outbox, with the same protection as above. Events of disconnected numbers need an explicit flag.

### 3.4 Meta rate limits (P0; O-6, O-7)

Meta says to build error handling on `error.code`, not on the HTTP status ([error codes](https://developers.facebook.com/documentation/business-messaging/whatsapp/support/error-codes)).

| Meta's answer | Result |
|---|---|
| Code 4, 80007, 130429 or 131056 on any 4xx | Retried |
| HTTP 429 with an unknown code or no code | Retried, as before |
| Code 0, 3, 10, 190, 368, 130497, 131031 or 131048, even on HTTP 429 | Final failure |
| Any other 4xx | Final failure, as before |
| 5xx, whatever the code | `UNKNOWN`, never retried, as before |
| Connection never established | Now "not sent" and retried; before `UNKNOWN` |

131048 is in Meta's throttling group, but it means the number is restricted because of spam reports. Waiting does not fix that, so it is not retried.

### 3.5 Schema bootstrap (P0)

`whatsapp-service/alembic/env.py` creates the schema if it is missing, before Alembic needs it. It checks first, so a database user without the `CREATE` privilege still works when the schema exists. It never drops or changes anything.

### 3.6 Delivery status consistency (P1; I-5, I-6)

- Updates for one message are processed one at a time, using a PostgreSQL lock on the Meta message id. A row lock alone would not cover a status that arrives before its message exists.
- A late failure report no longer replaces `READ`, or a delivery that happened after it.
- The outbound states and the rule never to retry `UNKNOWN` are unchanged.

### 3.7 Send limits and proxy trust (P1; S-6, S-3)

- New replies are limited per conversation, per user and per WhatsApp number; beyond that the API answers `429`. Retrying a reply that is already queued is never limited. If Redis is down, replies are allowed and a warning is logged.
- **Proxy trust was already fixed on `main`** (`cf61420`): services trust forwarded addresses only from private networks, and Nginx overwrites the header. No proxy setting was changed. New tests check this for every service's Dockerfile.

### 3.8 Health and readiness (P1)

- `GET /health/live`: the process answers.
- `GET /health/ready`: `200` only if the database, Redis, the schema revision and both workers are healthy, else `503`.
- `/health` shows the same components and still always answers `200`, because every container check depends on that.
- The outbound worker reports itself unhealthy if it makes no progress for three minutes.

## 4. Files, database and API compatibility

- 64 files change, this report included: 23 application files in whatsapp-service, 9 in webhook-service, 6 in shared-lib, plus tests, `.env.example` files and docs. Full list: `git diff --stat 9400fe1`.
- **Database:** no new migration and no table change. Heads stay `f6a2c4d8b7e3` (whatsapp) and `b7f2a5c8e913` (webhook). `alembic check` finds no difference between the whatsapp models and the database.
- **API:** no existing field, path or status code changed. New: the `429` on sending, three internal routes, two health routes, and extra entries in `/health`.
- **Shared library:** both additions are off unless a caller asks for them. Only whatsapp-service uses the retry, and only WhatsApp events use the routing check. Instagram, GMB, payment and all other services keep their exact behaviour.

## 5. New settings (whatsapp-service)

| Variable | Default | Meaning |
|---|---|---|
| `WHATSAPP_INBOUND_RETRY_DELAYS_SECONDS` | `[5,30,120,600,1800,3600]` | Waits between attempts |
| `WHATSAPP_ACCOUNT_CACHE_RECONCILE_INTERVAL_SECONDS` | `60` | How often Redis is repaired |
| `WHATSAPP_SEND_LIMIT_PER_CONVERSATION_PER_MINUTE` | `20` | `0` turns a limit off |
| `WHATSAPP_SEND_LIMIT_PER_USER_PER_MINUTE` | `60` | |
| `WHATSAPP_SEND_LIMIT_PER_NUMBER_PER_DAY` | `5000` | |

webhook-service has no new setting, but two existing ones are now required in production (§3.1).

## 6. Test results

Command for every suite, from the service directory: `python -m pytest -q`, with `DATABASE_URL`, `REDIS_URL` and `RABBITMQ_URL` pointing at the local test servers; large suites were split into parts that ran in parallel. Bootstrap check: `python -m alembic upgrade head`, then `python -m alembic check`. Environment: Windows, Python 3.14, local PostgreSQL 16.2 and RabbitMQ 3.13.7, `fakeredis` in place of Redis.

| Suite | Before (`9400fe1`) | After | Verdict |
|---|---|---|---|
| whatsapp-service | 389 tests: 381 passed, 8 failed ¹ | **535 passed** | Pass |
| webhook-service (includes Instagram webhooks) | 98 passed | **142 passed** | Pass |
| shared-lib | 641 passed, 2 failed ² | 650 passed, 2 failed ² | Same 2 failures |
| instagram-service | 623 passed | **623 passed** | Pass |
| gmb-service (full, 6 parallel parts) | not run in full | 5697 passed, 10 failed ³, 73 skipped | Same 10 failures on base |
| automation-service | not run | **307 passed** | Pass |
| notification-service | not run | **634 passed** | Pass |
| usage-service | not run | **59 passed** | Pass |
| payment-service | not run | 391 passed, 8 failed ⁴ | Same 8 failures on base |
| analytics-service | not run | not run | No local test environment |
| Migration tests, `alembic check` | 3 of 4 new tests fail | Pass | Pass |

1. Caused by the networked Redis stand-in, which does not support publish/subscribe fully. All 8 passed on the unmodified code with an in-process stand-in.
2. The tests need Redis to be *unreachable* or at a fixed address; the stand-in does not allow that.
3. Each of these 10 was run again on the untouched base commit, and failed there too: 3 need Linux signals, 4 need the `minio` host, 2 depend on time zones, 1 needs Redis to be unreachable.
4. The suite calls checkout more than 10 times a minute and hits payment-service's own limit. The full suite fails the same way on the base commit, and all 8 pass when run alone, on both trees.

Some runs used the in-process Redis stand-in and others the networked one, because a few suites work with only one of them. The table shows the setup that suits each suite; with the other one, automation (52), instagram (7) and usage (1) show failures that come from the stand-in. For automation and usage I confirmed the same failures on the base commit.

**Do the new tests detect the bugs?** Yes, checked by running them against the old code: the schema tests fail with production's error, `schema "whatsapp" does not exist`, and 6 of the 8 status tests fail.

**End-to-end run** with five real processes (webhook API, outbox worker, inbound consumer, WhatsApp API, outbound worker) and a local fake of Meta, starting from a database without the `whatsapp` schema. All 11 checks passed: migrations and readiness, forged webhook refused, message reaches the inbox, repeated webhook stored once, reply answered with HTTP 400 and code 130429, retried and sent, and receipts in the wrong order ending as `READ`. This was a one-off script and is not in the repository.

## 7. Security improvements

Forged webhooks refused (S-1), constant-time verify token (S-8), no secret values in start-up errors of either service, abuse limits on sending (S-6), proxy trust pinned by tests (S-3). Recovery endpoints need the admin credential, default to a dry run, record the operator, and show no message text, phone number or token.

## 8. Reliability improvements

| Failure | Before | Now |
|---|---|---|
| Database down while a message is stored | Dead-lettered, no replay tool | Retried for about 1 h 40 min, then kept and replayable |
| Redis loses its data | Every inbound message failed until owners reconnected | Repaired within a minute |
| Consumer queue does not exist yet | Message lost silently | Retried for about 2 h, then kept and requeueable |
| Meta rate limit on HTTP 400 | Reply failed for good | Retried |
| Two receipts at the same time | Could end in the older state | Always the newer state |
| Schema missing | Reported healthy | Not ready (`503`) |

## 9. Documentation updated

[Integration chapter 12](frontend-integration/12-whatsapp-service.md), [endpoint index](frontend-handbook/23-endpoint-index.md), [configuration reference](operations/configuration-reference.md), [runbook §5.9](operations/runbook.md#59-whatsapp-recover-inbound-messages-wa-2) (recovery and replay), and three architecture pages.

## 10. Deployment prerequisites

Each step needs its own approval. Nothing here has been done.

1. Read-only check of production: `ENVIRONMENT`, whether `META_APP_SECRET` is set, and the length of `META_VERIFY_TOKEN`. Changing the verify token also means changing it in Meta's webhook settings.
2. Back up the database, then run `alembic upgrade head` for whatsapp-service. The database user needs `CREATE` on the database, because the schema is missing in production (state of 2026-11-07).
3. Rebuild the images of whatsapp-service and webhook-service. Other services need no rebuild for this branch.
4. Start `whatsapp-inbound-consumer` **before** the webhook `outbox-worker`. Then start the WhatsApp API and `whatsapp-outbound-worker`.
5. Continue only when `/health/ready` answers `200`.
6. Preview the requeue of old `FAILED` events with `dry_run`, and decide which ones customers should still receive.

**Rollback:** deploy the previous images; no migration has to be undone. Do not delete the `whatsapp_inbound_events.retry.*` queues: their messages return to the main queue by themselves within an hour, and the old version can process them.

## 11. Known limitations

- **Not tested against Meta.** The code list comes from Meta's documentation. Which HTTP status Meta sends with each code is not documented; the code no longer depends on it.
- **Tests used `fakeredis`, not Redis**, and did not run in Docker or CI.
- **Older `FAILED` events** do not say whether the number was unknown or disconnected. The requeue decides from the number's state today.
- **Rate limits that Meta reports later, by webhook,** mark the message `FAILED` and are not retried automatically.
- **Realtime events can arrive in the wrong order** when two receipts are processed at once. The database is right; clients must refetch, as documented.
- **Readiness does not cover webhook-service's outbox worker**, which inbound messages also need.
- **After an account purge,** a copy of a message can stay in a retry or dead-letter queue until it drains. On replay it is discarded, because the account no longer exists.
- **A Meta success answer that is not JSON** (O-4) still takes 15 minutes to become `UNKNOWN`. This is safe, only slow.
- Statuses for messages Sendlo never sent stay in `whatsapp_unmatched_statuses`; there is still no clean-up.

## 12. WA-3 technical design (not implemented)

### 12.1 Starting point

Sendlo is an approved Meta Tech Provider with one Meta app, and customers let that app manage their WhatsApp Business Accounts (WABAs). Three things follow:

- Meta sends webhooks only for WABAs that are subscribed to Sendlo's app.
- Approval as a provider does not prove that production has the right permissions, tokens or webhook settings. Each must be checked.
- **`subscribed_apps` acts for the app that issued the token.** Today customers paste a token. If it was made with another app, subscribing with it would subscribe *that* app, and Sendlo would still receive nothing. WA-3 must check the token's app before subscribing.

### 12.2 Subscribing a WABA

Meta's API ([reference](https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-account/subscribed-apps-api)): `POST /{waba_id}/subscribed_apps` subscribes, `GET` lists, `DELETE` unsubscribes. The optional `override_callback_uri` should not be used; Sendlo has one webhook address.

Steps after the existing phone-number check in `connect`:

1. Ask Meta which app and permissions the token belongs to (`debug_token`). Refuse a token of another app with a clear message.
2. Check that `phone_number_id` belongs to `waba_id`. Today this is not checked (S-10).
3. Save the account, then `POST subscribed_apps`.
4. `GET subscribed_apps` and look for Sendlo's app id.

If step 3 or 4 fails, the account stays connected with status `PENDING`, and a worker tries again. Sending works meanwhile, so failing the whole connect would be worse. Subscribing twice is harmless; confirm this in staging.

Disconnecting must **not** unsubscribe while another connected Sendlo account uses the same WABA. Decide this under a lock per WABA.

**Permissions to confirm with Meta:** the reference page names none. The [webhook guide](https://developers.facebook.com/documentation/business-messaging/whatsapp/solution-providers/manage-webhooks) points to `whatsapp_business_management` and `whatsapp_business_messaging` with approved access.

### 12.3 Account health

New nullable columns on `whatsapp_accounts`, in one additive migration:

| Column | Values |
|---|---|
| `subscription_status` | `UNKNOWN`, `PENDING`, `SUBSCRIBED`, `NOT_SUBSCRIBED`, `ERROR` |
| `auth_status` | `UNKNOWN`, `OK`, `INVALID`, `MISSING_PERMISSION` |
| `health_checked_at`, `last_inbound_at` | time |
| `health_error_code` | Meta's number only, never its text |

- A new `whatsapp-account-health-worker` checks each connected account about every 6 hours, spread out to respect Meta's limits. Credential errors on send (0, 3, 10, 190) set `auth_status` at once.
- `GET /whatsapp/accounts` returns the new fields. `GET /whatsapp/accounts/{id}/health` returns the detail, and `POST …/health/recheck` runs a check, limited to a few per hour.
- Existing accounts start as `UNKNOWN`. Clients must show that as "not checked", not as an error.

### 12.4 Staging test for inbound

Needs a staging environment, a test WABA and a test number; none exists in the repository. Pass criteria: connect gives `SUBSCRIBED`; a real message reaches the inbox within 10 s; a reply arrives and ends as `READ`; a wrong signature is refused; stopping the consumer for 5 minutes loses nothing; clearing Redis recovers within 2 minutes. Record Meta's real answers, including the HTTP status that comes with 130429, as test data without personal content.

### 12.5 WebSocket authorisation (S-4)

A socket stays open after logout, restriction or deletion. Store the session id and the access token's expiry in the ticket, and check with every heartbeat (15 s):

- token expired: close with `4401`; the client gets a new ticket, as it already does;
- account restricted: close with `4403`; if the state is unknown, close too, as the API does;
- session revoked: needs a shared revocation signal from auth-service, which does not exist yet. Until then the token's expiry is the limit.

### 12.6 Single-use tickets (S-7)

Reading and deleting the ticket are two Redis commands, so two connections can use one ticket. Replace them with `GETDEL` (Redis 6.2 or later; the Compose file uses Redis 7). Test: 20 simultaneous connections with one ticket, exactly one accepted.

### 12.7 Realtime events for outbound state (O-11)

New event `outbound_send.updated` with `conversation_id`, `outbound_send_id`, `status`, `next_retry_at` and `updated_at`. No message text and no error text. Published only after the database commit, on every change to `QUEUED` (retry), `SENDING`, `SENT`, `FAILED` and `UNKNOWN`. It is a hint to refetch; polling stays supported. Clients ignore an event older than the `updated_at` they have. Also add `updated_at` to `message.status_updated`, which solves the ordering limitation in §11.

### 12.8 Worker speed (O-9)

One worker sends one message at a time, so a slow Meta delays every customer.

- **Outbound:** send several in parallel with `WHATSAPP_OUTBOUND_CONCURRENCY` (default 1, then raised in steps). Never more than one at a time per conversation, which keeps the order and respects Meta's limit per recipient. When a number gets 130429, or a WABA gets 80007, pause that number or WABA only.
- Two worker copies are already safe, because claiming a row is atomic. `container_name` in the Compose file must go before scaling.
- **Inbound:** the lock per message id added in WA-2 already makes parallel consumers safe.
- Measure first: queue age, sends per second, Meta response time. Target: the oldest queued reply is under 10 s old at the expected peak.

### 12.9 Graph API upgrade (urgent)

| Version | Released | Expires |
|---|---|---|
| **v21.0 (in use)** | 2 Oct 2024 | **21 Jan 2027** |
| v22.0 | 21 Jan 2025 | 20 May 2027 |
| v23.0 | 29 May 2025 | 8 Oct 2027 |
| v24.0 | 8 Oct 2025 | 18 Feb 2028 |
| v25.0 | 18 Feb 2026 | 29 Jul 2028 |
| v26.0 | 29 Jul 2026 | not set |

Source: [Meta's version table](https://developers.facebook.com/docs/graph-api/changelog/versions), read on 2026-12-23.

**Recommendation: v25.0**, which has over a year and a half left and has been out for ten months. After an expiry Meta reportedly answers with the next version instead of failing, so nothing would break visibly, but behaviour could change unnoticed.

The change itself is one setting, `WHATSAPP_GRAPH_API_BASE_URL`; no code. Before switching: read the changelogs for v22 to v25, then run connect, send, a forced error and a receipt in staging. instagram-service has its own setting and needs its own check.

### 12.10 Order of work

1. Graph API upgrade, before 21 January 2027.
2. `GETDEL` and WebSocket checks: small and independent.
3. Migration, token check, subscription and account health.
4. Staging test, which decides whether inbound is ready.
5. Realtime events, then worker speed.

## 13. Statement

**No production change was made.** No deployment, no change to a production database, credential, secret, or Meta app or webhook setting, no connection to production, no push and no merge. All tests used local, temporary servers. No GMB or Instagram application file was changed.
