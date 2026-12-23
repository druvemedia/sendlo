# WhatsApp PR review readiness: PR #14 (WA-2) and PR #16 (WA-3)

Written 2026-12-23 for commits `36974cf` (PR #14) and `38e1f3e` (PR #16). The CI and test numbers below are for those.

**Update, later on 2026-12-23** (solo maintainer review, not an independent approval). PR #14 is now at `afa6ac8`: `pamqp`
is declared, and a test covers a crash between the retry copy and the acknowledgement. PR #16 is now at `5217331`: it
contains PR #14's new commits, the migration no longer blocks webhooks during the index build (§5), and the time limit
for account deletion is fixed.
PR state checked against live GitHub the same day. Nothing has been merged or deployed.

## 1. Recommendation

**Neither PR is ready to merge.**

| PR | Verdict | Why |
|---|---|---|
| #14 (WA-2) | **Needs changes** | Nobody has reviewed it, and CI has not run together with the current `main`. No code defect was found that must be fixed before merging |
| #16 (WA-3) | **Blocked** | It depends on PR #14 and has no review. Both retention defects are fixed (§4.1); no other code defect is known that must be fixed before merging |

**Production deployment is blocked** separately: see §8.

The checks and this report come from the same author as the code (Claude). They do not replace a review by someone else.

## 2. PR status

| | PR #14 | PR #16 |
|---|---|---|
| Title | complete WA-2 reliability and security hardening | add WABA subscription and reconnect recovery |
| State | Open, draft, not merged | Open, draft, not merged |
| Head | `feature/whatsapp-wa2-hardening` at `36974cf` | `feature/whatsapp-wa3-subscription` at `38e1f3e` |
| Base | `main`, last tested at `9400fe1` | `feature/whatsapp-wa2-hardening` at `36974cf` |
| Size | 13 commits, 64 files, +3492 / −136 | 9 commits, 62 files, +3977 / −201 |
| Conflicts | None | None |
| Migrations | None | 4 |

- **PR #16 targets the exact head of the WA-2 branch**: both are `36974cf`.
- **`main` has moved** to `1c2ca11` (PRs #12, #13 and #17). It still merges cleanly with both branches. One file was
  changed on both sides, `shared-lib/sendlo_shared/event_bus/events.py`, in different places.
- **`main` has no branch protection.** GitHub would allow a merge without a review or with failing CI.

### Reviewer comments

There are none on either PR: no reviews, requested changes, comments or unresolved conversations. No reviewer has been
requested. This means "not reviewed yet", not "approved".

## 3. CI and test results

| Run | Result |
|---|---|
| PR #14 CI at `36974cf` | 14 of 14 jobs passed; 11,247 tests passed, 0 failed, 179 skipped |
| PR #16 CI at `38e1f3e` | 14 of 14 jobs passed; **11,354 tests passed, 0 failed, 179 skipped** |
| `main` CI at `1c2ca11` | 14 of 14 jobs passed |
| Either PR together with the current `main` | **Not run in CI** |

An earlier CI run of PR #16 failed because of a missing import that would have stopped webhook-service from starting.
`813c128` fixed it.

### Local run of `main` + WA-2 + WA-3

This was done on a temporary copy, on Windows with Python 3.14 (CI uses 3.13), **with WA-3 at `813c128`, before the
retention fixes**. It was not repeated since. No failure was traced to the merge.

| Suite | Result |
|---|---|
| whatsapp-service | 609 passed |
| webhook-service | 163 passed |
| notification-service | All 750 passed, 4 of them in a second run with Redis available |
| payment-service | All passed, some in a second run with Redis available |
| shared-lib | 656 passed, 2 failed. Both also fail on this PC without the merge and pass in CI |
| review-service | Not fully passing on this PC, see below |

review-service failures were:

- 8 time-zone tests: this PC has no time-zone data. The same 8 fail with `main` alone.
- 4 image tests: they need the `minio` storage server.
- 4 worker tests: the ones examined need Unix signals, which Windows lacks.
- 1 review-generation test: failed in the full run, passed when run again.

The merge changes no file in review-service. The other services were not run on the merged copy. CI must confirm all of
this.

### Local run of WA-3 at `38e1f3e`

| Suite | Result |
|---|---|
| webhook-service, including Instagram webhooks | 175 passed |
| whatsapp-service | 609 passed |
| instagram-service | 623 passed, 9 of them in a second run after a mistake in the test setup |
| gmb-service | 5,697 passed, 10 failed, 73 skipped |
| shared-lib | 650 passed, 2 failed |
| End-to-end, real processes and a simulated Meta | 18 of 18 checks passed; 8 of 8 for the retention fixes |

The GMB and shared-lib failures are the same as before the fixes. They come from this PC and pass in CI.

## 4. Critical findings

### 4.1 Retention: both defects are fixed (PR #16, `38e1f3e`)

The first version of this report found two cases in which message content outlived the 90 days. Both were reproduced by
tests that failed before the fix and pass after it.

| Defect | Status | Fix |
|---|---|---|
| **One webhook for several numbers.** Every event stored the whole webhook, so an expired message survived in the other numbers' events | **Fixed** | Each WhatsApp event stores only its own message or receipt. The clean-up reduces events stored before the fix to their own part |
| **Deleted or unknown numbers.** The clean-up only took failed events marked "(account disconnected)", so these never expired | **Fixed** | Every undelivered WhatsApp event (`HELD`, `FAILED` or `PENDING`) expires by its time of receipt alone. No account or routing entry is needed |

Three related problems were fixed in the same commit:

| Problem | Fix |
|---|---|
| **Late delivery.** An event past its time could still be delivered from `PENDING`, or be requeued by an admin before the clean-up ran | The worker and the requeue route check the age themselves |
| **Race.** The clean-up and the delivery could take the same `PENDING` event | The worker locks the event just before delivery and skips it if it is no longer due |
| **Batch size.** The clean-up ignored its limit: with a limit of 2 it expired 7 events in one transaction | The events are chosen and locked first, then exactly those are updated |

The setting, its limits, the API and the database schema did not change. Details: §3.5 of
`WHATSAPP_WA3_IMPLEMENTATION_REPORT.md`.

### 4.2 webhook-service will not start in production without real Meta secrets (PR #14)

With `ENVIRONMENT=production`, it refuses to start unless `META_APP_SECRET` is real and `META_VERIFY_TOKEN` is a
non-default value of at least 16 characters. This is intended, but the service also receives **Instagram** webhooks,
so a wrong value stops both channels.

### 4.3 Migrations must run before the new webhook-service starts (PR #16)

The new code reads and writes the column `held_for_account_id` for every event. Without the migration, storing any
webhook fails, Instagram included. The old code works with the migrated database, so migrating first is safe.

## 5. Other risks

Severity is a judgement. "Code" means found by reading the code, not reproduced.

### Security and privacy

| Severity | Risk | Basis |
|---|---|---|
| Medium | **Delivered** messages, and copies in the inbound dead-letter queue, have no retention period (§6). This was so before both PRs | Code |
| Low | A failed reply's `last_error` contains Meta's error text and is shown to the account owner. If Meta quoted a token there, it would be stored and shown. This was so before both PRs; whether Meta does it is unknown | Reproduced with an invented Meta reply |

No secrets were found in either diff.

### Migrations

| Severity | Risk | Basis |
|---|---|---|
| **Fixed** in `da4387b` | `c3d8a6f1e2b7` added a column and built an index in one transaction. That held an `ACCESS EXCLUSIVE` lock on `webhook.events` for the whole build, so it blocked reads **and** writes, Instagram's included. An earlier version of this report wrongly said that only new webhooks were blocked. The index is now a separate revision, `e6a1c9d4f3b7`, built `CONCURRENTLY` | Measured |
| Low | `c3d8a6f1e2b7` still needs that lock for a moment. If another transaction keeps the table busy, reads and writes can wait up to 5 s; then the migration gives up without changing anything and must be run again | Measured |
| Low | An interrupted build of `e6a1c9d4f3b7` leaves an unused `INVALID` index. Running the upgrade again replaces it | Reproduced |
| Low | Downgrading turns held messages into `FAILED` ones. They can still be requeued, but are not delivered automatically | Reproduced; no rows lost |

### Reliability

| Severity | Risk | Basis |
|---|---|---|
| Medium | **Open: clean-up health is not monitored.** The clean-up runs only in the outbox worker. If it keeps failing, only a log line says so (`outbox.held_expiry_failed`); the health check stays green and no alert exists. Expired messages are still not delivered, but their content is not deleted | Code |
| **Fixed** in `15ba564` | Deleting a user calls Meta for each WABA, but admin-service waited only 10 seconds. All calls to Meta now share 30 seconds, and admin-service waits 120 | Tested |
| Medium | A held message that cannot be published makes later messages of that number wait, for up to 1 hour between attempts | Code |
| Low | Message order relies on running exactly one inbound consumer. Retried messages can still arrive out of order | Code |
| Low | The outbox worker counts all held messages about every 2 seconds, which gets slower as they pile up | Code |

### Backward compatibility

| Severity | Risk | Basis |
|---|---|---|
| High, once `META_APP_ID` and `META_APP_SECRET` are set | Accounts connected with a token from the customer's own Meta app are marked `ACTION_REQUIRED`, and such tokens are refused with `422` when reconnecting. Customers cannot yet get a valid token in Sendlo | Code |
| Medium | Inbox sockets now close with `4401`, `4403` or `1013`; the web and mobile apps must reconnect correctly | Code |
| Medium | PR #14 deployed alone does not deliver messages from a disconnected period automatically; someone must requeue them | Code |
| Low | `unread_count` now also counts messages that arrive late | Code |
| Low | PR #14 changes the shared RabbitMQ client that every service uses. The new behaviour is optional and all suites passed in CI | Code, CI |

## 6. The 90-day retention, checked

**It covers undelivered messages only.**

| | Undelivered messages | Delivered messages |
|---|---|---|
| Which | WhatsApp events that never left webhook-service: `HELD`, `FAILED` or `PENDING` | `PUBLISHED` events in webhook-service, the inbox in whatsapp-service, and the inbound dead-letter queue |
| Retention | At most 90 days from receipt, then the content is deleted | **None. Not decided, and not changed by either PR** |
| Effect of `38e1f3e` | Both defects fixed | Own content untouched; copies of *other* events' content are removed |

What was checked for undelivered messages:

| Requirement | Result |
|---|---|
| Default 90 days; a higher value is refused (allowed: 1 to 90) | Yes |
| Counted from receipt; disconnecting again does not restart it | Yes |
| Hourly clean-up deletes the text, contact name and number, Meta message id and raw webhook | Yes |
| It works without an account or routing entry | Yes, since `38e1f3e` |
| An expired message is not delivered, even if the clean-up is late | Yes |
| An expired message cannot be requeued | Yes, also before the clean-up has run |
| Repeated, simultaneous and interrupted clean-ups are safe | Yes |
| Deleting a user also deletes held and expired events | Yes, for events present at that moment |
| Content is gone from **every** stored copy in webhook-service | Yes, since `38e1f3e`. Events stored before it are reduced by the new worker's first pass. Database backups keep their copy until they are rotated |

A minimal record stays: event and account ids, the business's phone number id, type, times and a duplicate hash.

### Regression tests

`test_whatsapp_retention_copies.py` has 12 tests, in addition to the 11 in `test_whatsapp_held_retention.py`. Before the
fix 8 of the 12 failed; now all pass. The other 4 cover behaviour that already worked.

| # | Test | Before the fix |
|---|---|---|
| 1 | One webhook, two numbers, the other one connected: no copy of the expired text is left, the other message is intact | Failed |
| 2 | The same with the other number disconnected too: only its own message is delivered later | Failed |
| 3 | Several messages and a receipt for one number are stored apart | Failed |
| 4 | Events stored before the fix are reduced to their own message; Instagram events stay as they are | Failed |
| 5 | A held message whose account was deleted expires; repeated clean-ups change nothing | Passed |
| 6 | A message for an unknown number expires and cannot be replayed | Failed |
| 7 | A `PENDING` message past its time is not delivered, and expires | Failed |
| 8 | An orphaned message within its time is kept and can be requeued | Passed |
| 9 | At the exact deadline an event expires and is not delivered | Passed |
| 10 | The clean-up and the delivery never both take the same event | Failed |
| 11 | Two clean-ups at once, a failure halfway, and the batch size | Failed |
| 12 | Delivered messages keep their own content | Passed |

Six parts of the old behaviour were also put back one at a time; at least one test failed each time.

### Missing tests

- The real Meta API: subscribing, token checks, and delivery after a reconnect.
- Migration time on a table of production size.
- An alert or health signal when the clean-up keeps failing.

## 7. Actions before merge, and merge order

### PR #14

1. Bring the branch up to date with `main` and let CI pass.
2. Have someone other than the author review it, especially the reply worker, the RabbitMQ retry code and the startup
   check in §4.2.
3. Mark it ready for review, then merge with a **merge commit**. A squash or rebase would make WA-2's commits appear
   again in PR #16 and could cause conflicts.

### PR #16, after PR #14 is merged

1. Change the base to `main`, bring the branch up to date and let CI pass.
2. Have someone other than the author review it, especially the migrations, the held-message delivery and the retention.
3. Mark it ready and merge.

Fixing the retention defects was the first step here. It is done (`38e1f3e`).

Recommended for both: turn on branch protection for `main` (one review and passing CI). The clean-up
alert can follow in a separate PR, but should be done before production.

**Order: #14, then #16.** Merging #16 first would only put WA-3 into the WA-2 branch, and so into PR #14. Other open
PRs (#11, #15, #18) have no conflicts with this work. #11 changes `docs/operations/runbook.md` too, so check that file
again if #11 merges first.

## 8. Staging and production blockers

### Staging

- There is no staging environment.
- A test WABA with a phone number and a separate Meta test app are needed.
- Test there: connect, receive, reply, disconnect, reconnect, and expiry with a short retention period, also for a
  deleted account.

### Production

| Blocker | Detail |
|---|---|
| Staging test against the real Meta API | Has never been done |
| Meta secrets for webhook-service | Must meet §4.2 before the new version starts |
| Database | Take a backup. The WhatsApp schema was missing in production on 2026-11-07, so its database user needs the right to create it. Check the size of `webhook.events` |
| Meta permissions | **Not verified.** Confirm advanced access for `whatsapp_business_messaging` and `whatsapp_business_management`, and that the `messages` webhook field is on |
| Customer sign-up | Embedded Signup does not exist, so customers cannot get a valid token. Do not set `META_APP_ID` and `META_APP_SECRET` in production before staging has passed and this is solved |
| Graph API version | v21.0 expires on 21 January 2027. The upgrade is neither made nor tested; v25.0 is recommended |
| Clean-up monitoring | Add a health signal or an alert for `outbox.held_expiry_failed`. Until then someone must watch the log |
| Send limits | There is no admin screen; changes need the internal network |

### Deployment order, once approved

1. Back up the database.
2. Run the migrations of webhook-service and whatsapp-service. If one reports a lock timeout, run it again.
3. Start whatsapp-service, its inbound consumer before its outbox worker.
4. Start webhook-service and its outbox worker.
5. Check that `/health/ready` returns 200 and that Instagram webhooks still arrive.

Deploy both PRs together, or close together. Before rolling webhook-service back, let the held messages be delivered:
the old version neither delivers nor expires them.
