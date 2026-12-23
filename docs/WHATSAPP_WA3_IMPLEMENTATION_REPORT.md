# WhatsApp WA-3: Implementation Report

Date: 2026-12-23 · Branch: `feature/whatsapp-wa3-subscription` · Based on WA-2 at `36974cf` (Draft PR #14)

## 1. Summary

The code for WA-3 is finished and tested against a simulated Meta API. It has **not** been tested against the real one.
Nothing was merged or deployed.

- **Connecting a number now makes Meta send us its messages.** Sendlo checks the token, subscribes its Meta app to the
  customer's WhatsApp Business Account (WABA) and reads the subscription back.
- **Each connection has a health status.** Failed or lost subscriptions are repaired automatically; the owner is told
  when only they can fix it.
- **Messages sent while a number is disconnected are kept for up to 90 days** and delivered in order after the same user
  reconnects. After 90 days their content is deleted. A review found two cases where it was not; both are fixed (§3.5).
- **An admin can change the three send limits** without a restart. The defaults are 20, 60 and 5,000, as confirmed.
- **Open inboxes see every state of a reply**, and sockets close when the user loses the right to them.

**Before customers can use it:**

1. **WA-2 must be merged first.** PR #14 is open, a draft and unmerged; WA-3 contains its commits.
2. **Customers have no way to get a usable token.** Only tokens issued for Sendlo's app can subscribe Sendlo's app.
   Customers get one through Meta's sign-up window (Embedded Signup), and Sendlo has neither that window nor the
   endpoint that exchanges its code. A token that a customer creates in their own Meta app is now refused. See §9.
3. **The new checks are off until `META_APP_ID` and `META_APP_SECRET` are set for whatsapp-service.** Holding messages,
   the realtime changes and the limits work without them.
4. **The Graph API version in use, v21.0, expires on 21 January 2027.** See §8.

## 2. Dependency on WA-2 (checked 2026-12-23)

| Item | State |
|---|---|
| PR #14 | Open, draft, not merged; no reviews; CI green |
| `origin/main` | `bd09d79`. It moved after PR #14 was opened (PR #12 and #13: payment, notification, review) |
| Conflicts between that `main` and this branch | None. The combination has not been tested; CI will do that |
| Merge order | WA-2 first, then this branch |

PR #14, its branch and its worktree were not changed.

## 3. Architecture

### 3.1 Connecting and subscribing

With `META_APP_ID` and `META_APP_SECRET` set, `POST /whatsapp/accounts/connect` does this:

1. Reads the phone number with the token (as before).
2. `debug_token`: is the token valid, issued for Sendlo's app, and does it have both permissions for this WABA?
3. Does the phone number belong to this WABA?
4. Saves the account.
5. Lists the WABA's subscribed apps; subscribes Sendlo's app if it is missing; lists them again to verify.

Steps 2 and 3 refuse unusable credentials with `422` and a code, before anything is stored. If step 5 fails for a
passing reason, the account stays connected as `PENDING`, because sending already works.

**Repair.** A loop in `whatsapp-outbound-worker` checks each connected account about every 6 hours, and unfinished ones
after 1 minute, then at growing intervals up to 1 hour. A credential error while sending brings the check forward.

**Three safety rules:**

- An error on Meta's or Sendlo's side never marks a customer's token as bad.
- A check that finishes after the owner reconnected or disconnected is thrown away.
- Restricted accounts are not checked.

**Different from the WA-2 design:** the loop is not a separate worker. Account deletion waits for a fixed list of
workers, and a new one would have changed that list in the shared library.

### 3.2 Disconnecting and reconnecting

Disconnecting does not unsubscribe the WABA, so Meta keeps sending. webhook-service stores those events as `HELD`.
After the reconnection its outbox worker delivers them:

- only to the same Sendlo account that disconnected;
- oldest first by Meta's timestamp, at most 50 per number and pass;
- new messages wait behind held ones, and nothing overtakes a message that failed to publish;
- delivery receipts are held and delivered too.

The inbound consumer now stores one conversation's messages one after the other, so the order survives there as well.
A repeated message is stored once. Held messages are inbound only: they never create a reply or use a send limit.

**Retention (approved 2026-12-23): at most 90 days from receipt.**

- An hourly pass in the outbox worker deletes the content of every WhatsApp event that is still undelivered, whatever
  the reason: message text, the customer's number and name, Meta's message id (it encodes the customer's number) and
  the raw webhook. It needs no account or routing entry.
- A minimal record stays with status `EXPIRED`: Sendlo's event and account ids, the business's phone number id, the
  message type, the times, and a hash that recognises duplicates.
- Delivery checks the age itself, so an older message is not delivered even if the clean-up is late.
- Disconnecting again does not restart the 90 days, and an expired message cannot be requeued.
- `WHATSAPP_HELD_RETENTION_DAYS` changes the period, from 1 to 90. The service refuses a higher value.

Deleting a user's data also deletes held messages and unsubscribes the WABA, unless another Sendlo user has a number in
it. A failing unsubscribe does not block the deletion. All calls to Meta in one deletion share 30 seconds;
admin-service allows 120 seconds for the whole step.

### 3.3 Send limits

An admin's values are stored in `whatsapp.send_limit_settings` and read for each new reply. An empty value means the
default from the environment; `0` means no limit. Changes are logged with the admin's id. **There is no screen in the
admin panel yet**, and admin-service does not pass these calls on; today they need the internal network.

### 3.4 Realtime

- **`outbound_send.updated`** is sent after each committed change of a reply's state, without message or error text.
- **`message.status_updated`** now has `updated_at`, so a client can ignore an older event.
- **Tickets are redeemed in one Redis step** (`GETDEL`), so two connections cannot use the same one.
- **Open sockets are checked every 15 seconds** and when the access token expires. They close with `4401` (expired),
  `4403` (restricted) or `1013` (restriction unknown, try later).

A logout is not visible to whatsapp-service, so that socket ends with its access token, after 15 minutes at most.

### 3.5 Two retention defects, found in review and fixed

**A. One webhook, several numbers.** Meta can put messages for several numbers into one webhook.

- *Cause:* each message became its own row in `webhook.events`, but every row stored the **whole** webhook in `payload`.
  When one message expired, its text stayed in the rows of the others.
- *Fix:* a WhatsApp row now stores only its own message or receipt, in Meta's format. Such rows have `event_version` 2.
  The clean-up pass also reduces older rows, whatever their status, to their own part. It finds that part by the stored
  fingerprint; if nothing matches, it empties `payload`, and the message itself stays in its columns.
- This also closes a gap in account deletion, where the same copies survived in another number's rows.

**B. Numbers Sendlo does not know.**

- *Cause:* the clean-up looked for `HELD` rows and for `FAILED` rows whose error text ended with
  `(account disconnected)`. Messages for a deleted or unknown number fail with a different text, so they never expired.
- *Fix:* every WhatsApp row that is `HELD`, `FAILED` or `PENDING` expires, by its time of receipt alone. This includes
  messages that failed for other reasons, such as a broker outage.

**Where message content is stored**

| Place | After the period |
|---|---|
| `webhook.events`: `whatsapp_message_text`, contact name and number, message id, `whatsapp_failed_reason`, `last_error` | Cleared or replaced |
| `webhook.events.payload` of the row itself | Emptied |
| `webhook.events.payload` of other rows from the same webhook | No longer holds a copy; older rows are reduced |
| Redis duplicate marker | Holds only a hash, for 24 hours |
| RabbitMQ and whatsapp-service's inbox | Receive a message only on delivery, so nothing undelivered is there |

**Also corrected while checking the clean-up**

- An event past its time could still be delivered if it was `PENDING`, for example after a long worker stop, or if an
  admin requeued it before the clean-up. The worker and the requeue route now check the age themselves.
- The clean-up and the delivery could take the same `PENDING` event. The worker now locks it just before delivery.
- The batch size of the clean-up was not respected: PostgreSQL ran the inner query several times and expired 7 rows
  with a limit of 2. The rows are now chosen first and updated afterwards.

**The deadline** uses UTC. An event received exactly 90 days ago is expired; the delivery uses the opposite condition, so
no event is both. Each batch is a transaction of its own, so a failed pass keeps what it finished and the next one goes
on. Passes can repeat or run at the same time. A late pass delays only the deletion, never allows a delivery.

**Deleted accounts.** Deleting a user removes that number's rows at once, as before. Messages that arrive afterwards, or
rows whose account disappeared in another way, expire 90 days after receipt. The minimal record stays.

Not changed: the setting, its limits, API fields, database schema, Instagram rows and delivered messages' own content.

## 4. API

| Method and path | Who | New |
|---|---|---|
| `POST /api/v1/whatsapp/accounts/connect` | User | `422` codes `WRONG_APP`, `MISSING_PERMISSION`, `WRONG_NUMBER`; fields `health`, `subscription_status` |
| `GET /api/v1/whatsapp/accounts` | User | The same two fields |
| `GET /api/v1/whatsapp/accounts/{id}/health` | User | New. Stored result; never calls Meta |
| `POST /api/v1/whatsapp/accounts/{id}/health/recheck` | User | New. At most 6 an hour per account |
| `GET`, `PUT /api/v1/internal/whatsapp/send-limits` | Admin credential | New |
| `GET /api/v1/internal/events/whatsapp/held` (webhook-service) | Admin credential | New. Counts only, no content |

No existing field, path or event was removed. One meaning changed on purpose: `unread_count` now also counts a message
that *arrived* after the last read, because late deliveries would otherwise be missed.

## 5. Database

All four migrations only add things.

| Service | Revision | Change |
|---|---|---|
| whatsapp-service | `a9b4d7e2c6f1` (after `f6a2c4d8b7e3`) | 7 columns on `whatsapp_accounts`; table `send_limit_settings` |
| webhook-service | `c3d8a6f1e2b7` (after `b7f2a5c8e913`) | Status `HELD`; column `events.held_for_account_id` |
| webhook-service | `d4e9b7f2a6c8` (after `c3d8a6f1e2b7`) | Status `EXPIRED` |
| webhook-service | `e6a1c9d4f3b7` (after `d4e9b7f2a6c8`) | Partial index on `events.held_for_account_id`, built `CONCURRENTLY` |

**Locks on `webhook.events`.** Every webhook is stored in this table, Instagram's included.

- `c3d8a6f1e2b7` adds a column, which takes an `ACCESS EXCLUSIVE` lock: it blocks reads **and** writes. The change itself
  is brief, but the migration must first wait for every open transaction on the table, and new queries queue behind it.
  It therefore gives up after 5 s. Nothing has been applied then; find the open transaction and run the upgrade again.
- `e6a1c9d4f3b7` builds the index while events are read and stored. It waits for older transactions, without blocking
  anyone. If it is interrupted, PostgreSQL keeps an unused `INVALID` index; running the upgrade again replaces it.
- An earlier version of `c3d8a6f1e2b7` built the index in the same transaction, so both locks lasted for the whole
  build. It was never released. A database that already ran it upgrades normally.

| Longest wait of a read or write, measured locally | Earlier version | Now |
|---|---|---|
| 1.2 million events, 1.3 GB, all in memory | 369 ms, growing with the table | 23 ms |
| Another transaction kept open for about 12 s | 10.3 s, without a limit | 5.0 s, then the migration gives up |

These are times from a development PC. The size of the production table has not been checked.

Existing accounts start as `UNKNOWN` and are checked in the worker's first passes once the app id and secret are set.

## 6. Files changed

Full list: `git diff --stat 36974cf`. The main ones:

| Area | Files |
|---|---|
| Subscription and health | `whatsapp-service/app/services/account_health.py` (new), `whatsapp_client.py`, `account_service.py`, `repositories/whatsapp_account_repository.py`, `api/v1/accounts.py` |
| Held messages | `webhook-service/app/workers/outbox_worker.py`, `repositories/event_repository.py`, `api/v1/internal_events.py`; `whatsapp-service/app/workers/whatsapp_inbound_consumer.py` |
| Limits | `whatsapp-service/app/services/send_limits.py`, `api/v1/internal_whatsapp_send_limits.py` (new) |
| Realtime | `whatsapp-service/app/api/v1/realtime.py`, `workers/whatsapp_outbound_worker.py` |

No file of GMB, Instagram, admin-service or the shared library was changed.

New settings: `META_APP_ID`, `META_APP_SECRET`, `WHATSAPP_ACCOUNT_CHECK_INTERVAL_SECONDS` (whatsapp-service) and
`OUTBOX_HELD_RELEASE_BATCH_SIZE`, `WHATSAPP_HELD_RETENTION_DAYS` (webhook-service).

## 7. Meta requirements (documentation read 2026-12-23)

| Need | What Meta documents |
|---|---|
| `whatsapp_business_messaging` | Webhooks for messages, and sending |
| `whatsapp_business_management` | WABA, phone numbers, subscriptions and the other webhooks |
| Access level | **Advanced access through App Review**, before customers can grant either permission |
| Token | A business token from Embedded Signup, or a system user token, issued for Sendlo's app |

Being an approved Tech Provider does not by itself prove that both permissions have advanced access. **Someone must
check this in the Meta app dashboard.** I had no access to it.

Sources: [subscribed apps](https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-account/subscribed-apps-api),
[managing webhooks as a provider](https://developers.facebook.com/documentation/business-messaging/whatsapp/solution-providers/manage-webhooks).

**Not documented, so to be confirmed in staging:** whether subscribing twice is harmless (the code avoids it), and what
`debug_token` answers for a token of another app (the code expects error 100).

**Tokens stay private.** They are encrypted in the database and never returned. `debug_token` takes the customer's token
in the URL, so request logging is silenced and only Meta's error numbers are stored or logged. Tests check this.

## 8. Assessment: worker concurrency and Graph API version

No change was made for either.

**Concurrency.** The outbound worker sends one message at a time, so one slow answer from Meta delays every customer.
For a small number of customers that is acceptable. Claiming a reply and claiming a check are both safe with several
workers (tested for checks here, for sends in WA-2). With several *inbound* consumers, however, the order within a
conversation is no longer guaranteed, because that lock lives inside one process. Keep one inbound consumer.
Measure the age of the oldest queued reply first; if it passes about 10 seconds, add parallel sending with at most one
message at a time per conversation.

**Version.** v21.0 expires on **21 January 2027**. After that Meta answers with the next available version instead of
failing, so behaviour could change unnoticed. In Meta's changelogs for v22 to v26 I found no breaking change for the
calls Sendlo makes. v27.0 already appears in Meta's guides; I have not read its changelog.
**Recommendation: v25.0** (valid until 29 July 2028), after the staging run in §11. The change is one setting,
`WHATSAPP_GRAPH_API_BASE_URL`. instagram-service has its own setting and needs its own check.

## 9. Known limitations

- **No customer sign-up flow.** Embedded Signup, the code exchange, registering the number (`/register`) and the
  customer's payment method are not built. AGENTS.md §10 requires separate approval for it. Until then only tokens
  created for Sendlo's own app work, such as a test WABA's.
- **Sendlo's app must have the `messages` webhook field switched on in Meta.** The code cannot see that setting, and
  `HEALTHY` does not cover it. `last_inbound_at` shows whether messages really arrive.
- **Nobody is notified** that messages are waiting, or that they expired.
- **The retention period is an environment setting**, not yet an admin one. Content is deleted within about an hour after
  the 90 days, or later if the worker was stopped. Database backups keep their own copy until they are rotated.
- **The 90 days cover undelivered messages only.** Copies of *delivered* messages in webhook-service's `events` table,
  and messages in whatsapp-service's dead-letter queue, still have no retention period, as before WA-3.
- **Failures of the clean-up are only logged** (`outbox.held_expiry_failed`). The health check does not show them.
- **Older rows are reduced by the new outbox worker's first pass**, not by the migration. Until it has run, they still
  hold the whole webhook. If webhook-service is rolled back, the old version stores whole webhooks again and the next
  WA-3 worker reduces them.
- **Messages that were lost before WA-3 stay lost.** Events marked `FAILED` for a disconnected number can still be
  requeued by hand (runbook §5.9).
- **Order is by Meta's timestamp, in whole seconds.** Within one second, the order of arrival counts.
- **Meta's own account warnings** (`account_update`, quality changes) are not processed.
- **Send limits are not enforced while Redis is down**, as decided in WA-2.

## 10. Tests

Local run on Windows, Python 3.14, PostgreSQL 16.2, RabbitMQ 3.13.7, a simulated Redis (`fakeredis`) and a simulated
Meta API. **Not run against Meta.**

CI also runs every service's suite on Linux with Python 3.13 and a real Redis: see the checks of PR #16. Its first run
found a missing import that stopped webhook-service from starting; Python 3.14 on this PC had hidden it. It is fixed.

| Suite | Result | Compared with WA-2 |
|---|---|---|
| whatsapp-service | **610 passed** | 535 before |
| webhook-service, including Instagram webhooks | **179 passed** | 142 before; includes 4 migration tests on temporary databases |
| instagram-service | **623 passed** | Same |
| gmb-service, full | 5,697 passed, 10 failed, 73 skipped | Same 10 failures, also on unmodified `main` ¹ |
| shared-lib | 651 passed, 2 failed | Same 2 failures ¹ |
| Migrations of both services | Upgrade passes, `alembic check` finds no difference | whatsapp also downgraded and upgraded again |
| admin-service, account deletion | 265 passed | Only the four test files of this feature that run without other services |
| analytics, automation, notification, payment, usage, review, auth | Not run locally; see CI | None of their code changed |

1. They need Linux signals, the `minio` host, time-zone support or an unreachable Redis, none of which this PC offers.

20 tests first failed because no Redis was listening for one file of instagram-service (19) and one test of gmb-service
(1). They passed when run again with a simulated Redis on the network; the table shows that result.

| You asked for | Where |
|---|---|
| Mocked Meta integration, subscription and verification | `test_account_health.py`, `test_account_health_api.py`, with `fake_meta.py` behind the real client |
| Inbound delivery, disconnect and reconnect, ordering, duplicates | `test_whatsapp_held_events.py`, `test_whatsapp_inbound_consumer.py`, end-to-end run |
| 90-day retention | `test_whatsapp_held_retention.py`, `test_whatsapp_retention_copies.py` |
| Rate limits | `test_send_limits.py`, `test_account_health_api.py` |
| WebSocket authorization, ticket concurrency | `test_realtime_authorization.py` |
| Outbound state events | `test_outbound_state_events.py` |

**Do the tests detect the bugs?** For the two concurrency fixes I put the old behaviour back. Without the conversation
lock, the order test fails. With separate read and delete, 25 of 25 simultaneous uses of one ticket succeed and the
ticket test fails.

**End-to-end run** with five real processes and a local fake of Meta: all 18 checks passed. It covered a subscription
that fails first and is repaired by the worker, a disconnection, six messages sent out of order plus one repeat and one
receipt, the reconnection, and a new message sent right after it. All eight messages arrived once and in order, no reply
was sent, and no log contained the token. This was a one-off script and is not in the repository.

### Tests of the retention fixes (§3.5)

`test_whatsapp_retention_copies.py` is new, with 12 tests. They use the real webhook route, PostgreSQL and RabbitMQ.
**Before the fix 8 failed**, both reported defects among them; the other 4 cover behaviour that already worked. After
it all 12 pass.

| Requirement | Tests |
|---|---|
| One webhook, two numbers: the expired text is gone from the whole table, the other message is intact and is delivered | 2 (the other number connected, or also disconnected) |
| Several messages and a receipt for one number are stored apart | 1 |
| Rows stored before the fix are reduced; Instagram rows are untouched | 1 |
| Account deleted, or number unknown: expires, keeps a minimal record, can't be replayed, repeated passes change nothing | 2 |
| Late clean-up: a `PENDING` event past its time is not delivered | 1 |
| Within the period, an orphaned message is kept and can be requeued | 1 |
| Exact deadline, clean-up during a delivery, two passes at once, failure halfway | 3 |
| Delivered messages keep their own content | 1 |

One existing test was changed on purpose: it had stated that undelivered events which failed for other reasons never
expire. One other test only got a new required argument.

**Do they detect the defects?** Six parts of the old behaviour were put back one at a time in a copy. Each time at least
one test failed.

**End-to-end:** with the real API and worker processes, one webhook for three numbers (disconnected, deleted, unknown)
was received, aged and cleaned up by a restarted worker. All 8 checks passed. This one-off script is not in the
repository. The larger end-to-end run above was repeated with
these fixes: all 18 checks passed again.

Commands, run in each service's folder with `DATABASE_URL`, `REDIS_URL` and `RABBITMQ_URL` pointing at local test servers:

```
python -m pytest -q -p no:cacheprovider -p inproc_redis          # inproc_redis: simulated Redis, local helper
python -m pytest -q -p no:cacheprovider -p inproc_redis tests/test_whatsapp_retention_copies.py
python -m alembic check                                          # webhook-service: no difference
```

whatsapp-service ran in 4 parts, instagram-service in 3 and gmb-service in 10 at the same time, each with its own database.
The table above shows the results of this repeated run.

## 11. Staging validation plan

**No staging environment exists yet, and this plan has not been carried out.**

**Needed first**

- [ ] A staging deployment with its own database, Redis, RabbitMQ and public HTTPS address
- [ ] A separate Meta **test app**, so that the live app's webhook settings are not touched
- [ ] A test WABA with a test number, and a phone that can write to it
- [ ] A system user token of the test app with both permissions, and a second token from a different app
- [ ] `META_APP_ID`, `META_APP_SECRET`, `META_VERIFY_TOKEN` of the test app; the `messages` field switched on
- [ ] All four migrations applied; `GET /health/ready` answers `200`

| # | Step | Pass if |
|---|---|---|
| 1 | Connect with the token of the other app | `422 WRONG_APP`; nothing stored. Record Meta's error code |
| 2 | Connect with a wrong number, then without one permission | `422 WRONG_NUMBER`, `422 MISSING_PERMISSION` |
| 3 | Connect correctly | `HEALTHY`, `SUBSCRIBED`; Meta's list shows the app |
| 4 | Send a message from the phone | In the inbox within 10 seconds |
| 5 | Reply | Events `SENDING`, `SENT`; the message ends as `READ` |
| 6 | Disconnect; send 10 messages from two phones; wait 10 minutes | Inbox unchanged; `held` shows 10 |
| 7 | Reconnect, and send one more message at once | All 11 arrive once, in order, unread; no reply is sent |
| 8 | Disconnect, send a message, set `WHATSAPP_HELD_RETENTION_DAYS=1`, restart the worker after a day | The row is `EXPIRED` and contains no content; reconnecting delivers nothing. Repeat with a number whose account was deleted |
| 9 | Remove the subscription by hand, then "Check again" | Subscribed again, `HEALTHY` |
| 10 | Revoke the token in Meta, then reply | Reply `FAILED`; health becomes `ACTION_REQUIRED`, `INVALID_TOKEN` |
| 11 | Set the conversation limit to 2, send 3 replies | The third gets `429`; reset with `null` |
| 12 | Keep a socket open for 16 minutes; open two with one ticket | Closes with `4401`; only one opens |
| 13 | Search all logs for the token | Not found |
| 14 | Repeat 3 to 10 with v25.0 | Same results |

Record Meta's real answers, without personal content, and compare them with `whatsapp-service/tests/fake_meta.py`.

## 12. Deployment and rollback

Every step needs separate approval, and the WA-2 steps come first.

1. Back up the database. Run the four migrations. If webhook-service's upgrade reports a lock timeout, run it again (§5).
2. Deploy whatsapp-service (API and both workers), then webhook-service (API and `outbox-worker`).
3. Check `/health/ready`. Without the new settings, connecting works as before.
4. Set `META_APP_ID` and `META_APP_SECRET` for whatsapp-service and restart it. Existing accounts are then checked and
   **subscribed at Meta**. Start this step only after staging has passed.
5. Watch `subscription_status`, and webhook-service's `held` list.

**Rollback.** Remove the two settings to stop all new calls to Meta. The previous images work with the new columns, but
the previous webhook-service does not know the status `HELD`: **reconnect or empty the held events before rolling it
back**, or they stay undelivered, and are not deleted after 90 days, until WA-3 is deployed again. Do not undo the migrations.

## 13. Statement

**No production change was made.** No deployment, no change to a production database, credential or secret, and no change
to a Meta app, webhook or subscription. No call was made to Meta's API; only its public documentation was read. PR #14
and the other worktrees were not changed.
