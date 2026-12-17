# GMB Backend Comprehensive Audit: Photos, Account Deletion, Services Auto-Fix

Date: 2026-12-15. Scope: audit only. No code, schema, configuration, flag or data was changed.

---

## 1. Executive summary

The three features are carefully built, and their most dangerous paths are safe in code. Google writes are never blindly repeated, existing Google services are never removed by a fix, and account identity is deleted last. None of the three is ready to be switched on for real owners.

| Area | Verdict | Main reason |
|---|---|---|
| GMB Photos | READY WITH CONDITIONS | A short MinIO outage permanently fails queued photos, and the message tells owners to re-upload, which is then refused as a duplicate (PH-01, PH-02). |
| Account Deletion | NOT READY | Legal retention decisions are open, message data keeps arriving after deletion, and worker enforcement is not proven before a deletion runs (AD-01 to AD-04). |
| Services Auto-Fix | NOT READY to activate | The write path is sound, but it has never run against real Google, ignores edits already pending on Google, and lacks the documented activation prerequisites (SF-01 to SF-04). |
| Cross-system reliability | NOT READY | Automation consents survive when a Google account moves to a different Sendlo user (XS-01). |
| Security | NOT READY | IP rate limits can be bypassed, one internal credential is shared by all services, the app uses a superuser database role, and credential files are committed to git (SEC-01 to SEC-04). |
| Staging deployment | NOT READY | No hosted staging environment exists, and release scope and migration state are unresolved (section 11). |
| Production deployment | NOT READY | Every staging blocker applies, plus no staging sign-off. |

**Findings:** 44 in total: 0 Critical, 8 High, 17 Medium, 17 Low, 2 Informational.

**The three to fix first:**

1. **XS-01**: a new Sendlo owner inherits another person's auto-reply and auto-post consent.
2. **SEC-01**: any client can spoof its IP address, which defeats every IP rate limit, including the OTP limit.
3. **PH-01**: photo publishing cannot recover from a brief storage outage.

**The seven enforcement requirements** (section 6) are all implemented in the seven services. One gap applies to all of them: the pre-deletion check asks each service's API process, not its worker containers, where much of the enforcement runs.

### How far the evidence goes

- Findings come from reading source at the audited revision, plus small local probes of pure functions.
- 499 database-free GMB tests passed offline. Eight more in the same files, and most of the admin-service tests tried, could not run because no database was provided. They failed only on the refused database connection, so they say nothing either way.
- Database-backed, MinIO-backed and migration tests were **not** run. Nothing was checked against real Google, staging or production.
- Items marked "unverified" need a live or integration check before anyone relies on them.

---

## 2. Audited Git SHA and branch

| Item | Value |
|---|---|
| Repository | `sendlo/backend` |
| HEAD | `1e8b777a3efa31cc1b768de3b602908cf47a06fb` |
| Branch | `feature/gmb-autofix-p3-services`, same commit as `origin/main` |
| Local `main` | `5faaf80`, 11 commits behind `origin/main` |
| Stashes / extra worktrees | None |
| Untracked before the audit | `docs/WHATSAPP_BACKEND_COMPLETE_AUDIT.md`, `docs/audits/GMB_AUTOFIX_P2_P3_DEPLOYMENT_READINESS.md` (both left unchanged, verified by SHA-256) |
| Added by this audit | This file only |

Flag defaults at this revision: `GMB_FIX_ENABLED=false`, `GMB_SERVICES_FIX_ENABLED=false`, `ACCOUNT_DELETION_ENABLED=false`, `GMB_LOCATION_PHOTOS_ENABLED=false`, `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=false`.

---

## 3. Architecture and service inventory

### Photos (`gmb-service`)

| Part | Location |
|---|---|
| API | `app/api/v1/location_photos.py` |
| Logic and publisher | `app/services/location_photo_service.py` |
| Worker | `app/workers/location_photo_worker.py` (container `gmb-location-photo-worker`) |
| Image and storage | `app/services/image/photo_normalizer.py`, `photo_storage.py`, `shared-lib/sendlo_shared/storage/__init__.py` |
| Tables | `gmb_location_photos`, `gmb_location_photo_batches` (migration `d8b3f1a6c2e4`) |
| Contract | `docs/GMB_FRONTEND_INTEGRATION.md` §27.25 (backend only, no frontend yet) |

Flow: upload → validate and re-encode → private MinIO object → `QUEUED` row → worker claim → Google upload → durable marker → `media.create` → `PUBLISHED`, `FAILED` or `UNKNOWN`.

### Account deletion (auth, admin and eleven downstream steps)

| Part | Location |
|---|---|
| Request lifecycle, restriction, identity purge | `auth-service/app/services/account_deletion_service.py`, `admin_user_service.py` |
| Orchestration | `admin-service/app/services/account_deletion_worker_service.py`, `deletion_plan.py`, `user_deletion_service.py` |
| Worker | `admin-service/app/workers/account_deletion_worker.py` (container `account-deletion-worker`) |
| Restriction gate and probe | `shared-lib/sendlo_shared/account_restrictions.py`, `account_restriction_status.py` |
| Cleanup | `app/services/admin_purge_service.py` in each downstream service |

There are two paths. The self-service request has a seven-day cancellation window and then runs a 14-step plan. The manual admin hard delete runs a lock and a propagation wait, then the same plan.

### Services auto-fix (`gmb-service`, with admin proxy)

| Part | Location |
|---|---|
| Owner API | `app/api/v1/service_fixes.py`, `audit_fixes.py` |
| Proposal, options, approval | `app/services/fix/service_proposals.py` |
| Merge, fingerprint, read-back | `app/services/fix/service_merge.py` |
| Validation | `app/services/fix/service_validation.py` |
| Execution and reconciliation | `app/services/fix/executor.py`, `service_kind.py` |
| Worker | `app/workers/gmb_fix_worker.py` (container `gmb-fix-worker`) |
| Manual resolution | `app/services/fix/resolution.py`, `admin-service/app/api/v1/gmb_fix_resolutions.py` |
| Migrations | `f7c2a9d4e1b6`, `4bb17dfc6184`, `d8a3f5c2e917`, `a7e2c9d4b3f1`; admin `c9e2f4a7d815` |

### Finding format

Each finding states severity, type, service, code, evidence, reproduction, impact, fix, tests and approval. The types are:

- **Confirmed bug**: the code does something its own contract or documentation says it should not.
- **Missing functionality**: a needed behaviour does not exist.
- **Security weakness**: a control can be bypassed or is too weak.
- **Documentation gap**, **Unverified assumption**, **Accepted limitation**: as named.

"Reproduction" describes how to trigger the problem. Unless a finding says "probed", it was derived from code and not executed.

---

## 4. Photos findings

### What works

- Every route checks ownership through user → account → location. A foreign id returns 404. Writes also refuse restricted accounts.
- Files are decoded and re-encoded to a metadata-free JPEG. Format, size, dimensions and decompression bombs are limited.
- Object keys are server-generated. The bucket is private, with no presigned URLs and no nginx route.
- `(location, sha256)` is unique, and uploads accept an optional idempotency key tied to the files.
- A marker is committed before `media.create`. An ambiguous result becomes `UNKNOWN` and is never retried automatically, so the worker cannot create duplicates on Google by itself.
- Claims are conditional updates with a token. Stale claims are taken over safely.

### PH-01: A short MinIO outage permanently fails queued photos

- **Severity / type:** High. Confirmed bug.
- **Service:** gmb-service, shared-lib.
- **Code:** `shared-lib/sendlo_shared/storage/__init__.py:191-201` (`download`); `gmb-service/app/services/location_photo_service.py:679-683` (`LocationPhotoPublisher.run`) and `:81` (`FAILURES`).
- **Evidence:** `download` catches every exception and returns `None`. The publisher treats any empty result as `LOCAL_COPY_MISSING`, whose retryable value is `False`. An unreachable store therefore looks identical to a deleted file.
- **Reproduction:** Queue photos, stop MinIO, let the worker run one pass, restart MinIO. The photos stay `FAILED` although their files are intact.
- **Impact:** Every photo due during the outage fails for good and Retry is refused. Recovery needs manual work by each owner (see PH-02).
- **Fix:** Add a strict download that separates "not found" from "unavailable". Requeue with backoff on unavailable, and keep the permanent failure for a confirmed missing object.
- **Tests:** Worker with the store raising a connection error (requeued); store reporting not found (permanent); recovery after the outage.
- **Approval:** None beyond the normal fix approval.

### PH-02: "Upload it again" is refused as a duplicate

- **Severity / type:** Medium. Confirmed bug.
- **Service:** gmb-service.
- **Code:** `location_photo_service.py:81` (message), `:273` (`sha256_exists` check in `upload_batch`); unique index `uq_gmb_location_photos_location_sha256`.
- **Evidence:** The failure text says "The stored photo is missing; upload it again". The duplicate check matches any row for that location, whatever its status, including `FAILED` and `REMOVED`.
- **Reproduction:** Let a photo fail with `LOCAL_COPY_MISSING` or `GOOGLE_REJECTED`, or remove a published photo from Google, then upload the same file.
- **Impact:** The owner follows the instruction and is refused. The workaround, deleting the Sendlo record first, is not documented.
- **Fix:** Exclude `FAILED` and `REMOVED` rows from the duplicate rule, or reuse the old row on re-upload. This changes the unique index, so it needs a migration.
- **Tests:** Re-upload after each terminal status; concurrent re-upload; `UNKNOWN` and `PUBLISHED` still refused.
- **Approval:** Product, for the intended duplicate rule.

### PH-03: Orphaned private photos are never cleaned up

- **Severity / type:** Medium. Missing functionality.
- **Service:** gmb-service.
- **Code:** `location_photo_service.py:262-338` (`upload_batch`), `:351` (`_delete_objects`), `:420-447` (`delete_local`).
- **Evidence:** Objects are stored before the database commit. A process kill or request cancellation in between leaves files with no row. A failed delete after commit is only logged as `gmb_photo.orphaned_private_copy`. No job compares the bucket with the table.
- **Reproduction:** Kill the API between the MinIO write and the commit, then list the bucket.
- **Impact:** Private customer photos persist with no record, no expiry and no link to account deletion.
- **Fix:** Add a periodic sweep that deletes objects older than a safe age with no matching row. Run it in dry-run mode first.
- **Tests:** Orphan deleted after the age limit; recent object kept; referenced object never deleted; store failure leaves state unchanged.
- **Approval:** Owner, because it deletes stored data.

### PH-04: Failed, unknown and queued photos have no retention limit

- **Severity / type:** Medium. Missing functionality.
- **Service:** gmb-service.
- **Code:** `app/repositories/gmb_location_photo_repository.py:173-183` (`list_local_copies_expired`).
- **Evidence:** Only `PUBLISHED` and `REMOVED` photos qualify for the 30-day cleanup. Batch rows with original filenames also have no limit.
- **Reproduction:** Leave a photo in `FAILED` for longer than the retention period. Its private copy stays.
- **Impact:** Storage grows, and private images stay indefinitely, including `ACCOUNT_DELETED` photos after deletion.
- **Fix:** Define a period for each status and for batch rows, then extend the sweep.
- **Tests:** Each status before and after its period; account-deleted photos.
- **Approval:** Product and legal, for the periods.

### PH-05: Image processing blocks the whole GMB API

- **Severity / type:** Medium. Confirmed bug (performance).
- **Service:** gmb-service.
- **Code:** `location_photo_service.py:280` (synchronous `normalize_photo` inside async `upload_batch`); `gmb-service/Dockerfile:34` (one uvicorn process).
- **Evidence (probed):** Decoding and re-encoding took 0.30 s for 12 MP, 0.51 s for 24 MP and 1.64 s for 88 MP on the audit machine. The call runs on the event loop, so nothing else is served meanwhile.
- **Reproduction:** Upload a batch of ten large photos and time an unrelated GMB request.
- **Impact:** All GMB users see stalls of seconds during a bulk upload, and health checks can time out.
- **Fix:** Run normalisation in a bounded thread or process pool and limit concurrent decodes to protect memory. The logo upload uses the same pattern.
- **Tests:** An unrelated request completes while a slow normalisation runs; the concurrency limit holds.
- **Approval:** None beyond the normal fix approval.

### PH-06: Upload limits surface as unclear errors

- **Severity / type:** Low. Documentation gap and contract mismatch.
- **Service:** nginx, gmb-service.
- **Code:** `infra/nginx/nginx.conf:69-70` (30 s timeouts); `infra/nginx/conf.d/sendlo.conf` location `/api/v1/gmb`.
- **Evidence:** Ten files of 15 MB are allowed by the API, but nginx accepts 20 MB in total (documented) and answers 413 as HTML, not the API's JSON. A batch slower than 30 s returns 504 while the batch is still saved.
- **Reproduction:** Send a 25 MB batch. Separately, slow MinIO so that the request passes 30 s, then resend without an idempotency key.
- **Impact:** The client cannot show a clear message. A resend without a key reports every file as a duplicate.
- **Fix:** Require the idempotency key in the frontend contract, return JSON for 413, and set a longer timeout for this one path.
- **Tests:** Replay after a lost response; 413 body shape.
- **Approval:** Infrastructure, for the nginx change.

### PH-07: Google's retry delay is followed without a limit

- **Severity / type:** Low. Confirmed bug.
- **Service:** gmb-service.
- **Code:** `location_photo_service.py:763-776` (`_requeue_or_fail`); `google_client.py:319` (`_parse_retry_after`).
- **Evidence:** The delay is the larger of the backoff and `Retry-After`, with no cap and no jitter.
- **Reproduction:** Return a 429 with a very large `Retry-After` from a fake Google client.
- **Impact:** One unusual header can park a photo for days, and equal delays retry in bursts.
- **Fix:** Cap the delay (for example at one hour) and add jitter.
- **Tests:** Very large, missing and date-format headers.
- **Approval:** None.

### PH-08: Unresolved photos need manual checking

- **Severity / type:** Low. Accepted limitation.
- **Service:** gmb-service.
- **Code:** `location_photo_service.py` (`sync` considers only `PUBLISHED` rows); takeover in `gmb_location_photo_repository.py`.
- **Evidence:** An `UNKNOWN` photo is resolved only by the owner, as documented in §27.25. If a slow upload is taken over as `UNKNOWN` and then succeeds, the late success is discarded (`claim_lost`) and the row stays `UNKNOWN`. MinIO client timeouts against the 300 s claim period are unverified.
- **Reproduction:** Time out `media.create` after Google accepted it.
- **Impact:** The photo is live on Google while Sendlo says "unknown". If the owner retries without checking, Google gets a duplicate.
- **Fix:** Keep the manual rule. Record a late confirmed success when the row is still `UNKNOWN` for the same attempt.
- **Tests:** Late success after takeover; no automatic resend.
- **Approval:** Product.

### PH-09: No limit on stored photos per location

- **Severity / type:** Low. Missing functionality.
- **Service:** gmb-service.
- **Code:** `location_photos.py`, `upload_batch`.
- **Evidence:** The only limit is an hourly upload rate per IP address. There is no per-location count and no plan check.
- **Reproduction:** Upload distinct photos over several days.
- **Impact:** Unbounded storage cost. The IP limit can also be bypassed (SEC-01).
- **Fix:** Add a per-location cap and, if wanted, a plan limit.
- **Tests:** Cap reached; concurrent uploads at the cap.
- **Approval:** Product.

---

## 5. Account Deletion findings

### What works

- State changes are single conditional updates on the database clock. Cancelling and starting deletion exclude each other.
- A user can have only one open request, enforced by the database. The request restricts the account and revokes sessions in the same transaction.
- The self-service worker checks all seven services before it starts or continues a deletion. If any cannot confirm, nothing is deleted.
- Steps use leases with tokens, exponential backoff and a dead-letter state that only a super admin can re-arm.
- Identity is removed only when every other step is complete. A blocked or failed step never counts as done.
- Google revocation must be confirmed, or the GMB step fails and is retried.
- Billing rows are never removed while a payment mandate could still be active.
- Usage, notification and analytics refuse late events for a deleted user.

### AD-01: Retention periods are undecided and nothing erases retained data

- **Severity / type:** High. Missing functionality awaiting a legal decision.
- **Service:** gmb, review, payment, usage, analytics, notification.
- **Code:** `gmb-service/app/services/admin_purge_service.py:61-66` (`D1_RETENTION_PERIOD`) and the same constant in review-service; `payment-service/app/services/admin_purge_service.py`.
- **Evidence:** The code records "open — pending legal decision D1 (no period has been set)" for GMB, review, customer and payment data. No job ever removes it. Product decision D6 keeps this data on purpose.
- **Reproduction:** Complete a deletion. Reviews, private customer feedback, posts, photos and payments remain with no end date.
- **Impact:** Personal data of owners and their customers is kept forever, and nobody can reach it through the product. Whether that is lawful is not a technical question.
- **Fix:** Get a decision for each data class, then build a second-phase erasure job (see also AD-04).
- **Tests:** Erasure after each period; legal hold; repeat runs are safe.
- **Approval:** **Legal and owner.**

### AD-02: Customer messages keep arriving after deletion and are kept forever

- **Severity / type:** High. Missing functionality, already documented.
- **Service:** webhook-service.
- **Code:** `webhook-service/app/services/admin_purge_service.py`; `admin-service/app/services/account_deletion_worker_service.py:116-121` (`DEPENDS_ON`); design in `H1_WEBHOOK_EVENT_RETENTION_DESIGN.md` ("design only; not implemented").
- **Evidence:** Webhook events are removed once, before the Instagram and WhatsApp steps. WhatsApp cannot be unsubscribed from Sendlo's side, and Instagram unsubscription is best-effort. Later events are stored before the account is resolved, and the service has no retention job.
- **Reproduction:** Delete an account with a connected WhatsApp number, then send a message to that number.
- **Impact:** Message text and phone numbers of third parties accumulate for an account that no longer exists. The deletion plan promises to delete this category.
- **Fix:** Implement the approved design: a purged-account marker plus a retention period for unresolved events.
- **Tests:** Event after the purge; event during the purge; the same number connected by a new owner.
- **Approval:** **Legal and owner**; production-critical service.

### AD-03: The pre-deletion check does not cover worker containers

- **Severity / type:** Medium. Missing functionality.
- **Service:** admin-service and all seven gated services.
- **Code:** `deletion_plan.py:237-251` (`preflight`), `:196-206` (`http_status_fetcher`); `account_restriction_status.py`.
- **Evidence:** The probe is answered by each service's API process. Workers are separate containers that read the enforcement flag at their own start. Nothing checks them.
- **Reproduction:** Enable enforcement and restart only the API container of one service. The probe reports enabled while its worker still allows everything.
- **Impact:** After a partial restart or rollback, a deletion can run while a worker still posts, replies or sends for that account.
- **Fix:** Have each worker record its enforcement state, version and heartbeat in its service's database, and include that in the probe. Until then, make it a manual release check.
- **Tests:** Worker with enforcement off, stale or missing blocks the preflight.
- **Approval:** Infrastructure, for the rollout check.

### AD-04: Database protection on fixes will block a future erasure

- **Severity / type:** Medium. Unresolved design conflict.
- **Service:** gmb-service.
- **Code:** migration `d8a3f5c2e917` (`gmb_fix_manual_resolution_guard`, `gmb_fix_coordination_guard`, `ON DELETE RESTRICT`).
- **Evidence:** A fix with an unresolved or manually resolved write cannot be deleted, its `user_id` cannot change, and a location holding one cannot be deleted by cascade. Deleting an account cancels `UNKNOWN` fixes, which puts them in this protected group.
- **Reproduction:** Delete an account that has an `UNKNOWN` fix, then try to erase its location.
- **Impact:** A legal erasure order could not be carried out with ordinary SQL.
- **Fix:** Design a sanctioned erasure procedure before any protected row exists. One option is to anonymise the owner while keeping the safety history.
- **Tests:** Erasure of a protected fix keeps blocking unsafe writes but removes identity.
- **Approval:** **Legal and owner.**

### AD-05: Deletion can be enabled without enforcement

- **Severity / type:** Medium. Missing functionality.
- **Service:** auth-service.
- **Code:** `auth-service/app/core/config.py:131`; `app/api/deps.py:60-66`.
- **Evidence:** No startup or request check links `ACCOUNT_DELETION_ENABLED` to enforcement in the seven services. The rule exists only in the runbook.
- **Reproduction:** Turn deletion on with enforcement off, then submit a request.
- **Impact:** The request is accepted and sign-in stops, but scheduled posts, automatic replies and messages continue during the seven-day window. Data is still safe, because the worker refuses to start the deletion.
- **Fix:** Refuse new requests, or raise a critical alert, until all seven services confirm enforcement.
- **Tests:** Enabled without enforcement; one service unavailable.
- **Approval:** Product, for what the user sees.

### AD-06: The manual delete waits less than the longest possible delay

- **Severity / type:** Medium. Known open item.
- **Service:** admin-service, shared-lib.
- **Code:** `deletion_plan.py:253-283` (`propagate`); `account_restrictions.py:313-352` (`_snapshot`).
- **Evidence:** The wait is the refresh time plus 5 s (20 s by default). A process that cannot reach auth-service may use its old copy for up to `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` (60 s). Also, `_store` (`:299`) overwrites the shared copy without comparing source times, so a slow older answer can replace a newer one.
- **Reproduction:** Cut one worker's access to auth-service, lock an account, and watch that worker for 60 s.
- **Impact:** A short period in which a locked account can still trigger an outside action during cleanup. Only the manual path is affected, since self-service waits seven days.
- **Fix:** Wait for the maximum staleness plus a margin, and only store a snapshot that is newer.
- **Tests:** Worker with stale memory; out-of-order snapshot writes.
- **Approval:** None beyond the normal fix approval.

### AD-07: Login history keeps email, phone and IP after deletion

- **Severity / type:** Medium. Decision needed.
- **Service:** auth-service.
- **Code:** `auth-service/app/models/login_attempt.py:25-29`; `user_repository.py` (`hard_delete` docstring).
- **Evidence:** Attempts store the identifier and IP address in plain text. They are deliberately kept when the user is deleted, and no code prunes them.
- **Reproduction:** Delete an account, then search login attempts by its email.
- **Impact:** A deleted person stays directly identifiable with no end date.
- **Fix:** Set a period and prune, or replace the identifier with a keyed hash after deletion.
- **Tests:** Pruning; the lockout rule still works.
- **Approval:** **Legal and owner.**

### AD-08: The GMB deletion report is inaccurate

- **Severity / type:** Low. Confirmed bug (includes the known item "F2").
- **Service:** gmb-service.
- **Code:** `admin_purge_service.py:266-290` (result), `:313-342` (`_description_fixes_on_google`).
- **Evidence:** Three statements are wrong or unproven:
  - The count has no filter on fix type, so services fixes are reported as description fixes.
  - The report says all photo objects are retained, but the photo sweep later deletes copies of published and removed photos.
  - `credentials_destroyed` is the number of accounts found, not a check. Accounts are read without a lock (`:177`), so a token refresh running at the same time can write an access token back. Google has already revoked it and the account stays disconnected.
- **Reproduction:** Purge an account with one applied services fix and one published photo.
- **Impact:** The stored evidence of what was deleted is misleading.
- **Fix:** Count by fix type, describe photo retention correctly, lock the account rows and read them back.
- **Tests:** Mixed fix types; refresh during the purge.
- **Approval:** None beyond the normal fix approval.

### AD-09: A few messages can go out just after a restriction

- **Severity / type:** Low. Accepted limitation.
- **Service:** whatsapp-service, notification-service.
- **Code:** `whatsapp_outbound_worker.py:904-926` (`run_once`); `delivery_dispatch_service.py:74-85` (`dispatch_batch`).
- **Evidence:** Restriction is read once per batch, and items then send one by one without another check.
- **Reproduction:** Restrict an account while a batch holding its messages is being sent.
- **Impact:** A few messages may leave after the restriction. The seven-day window covers the self-service path.
- **Fix:** Check again per item just before sending.
- **Tests:** Restriction between selection and send.
- **Approval:** None beyond the normal fix approval.

### AD-10: A request and a manual delete at the same moment can conflict

- **Severity / type:** Low. Confirmed race, very small window.
- **Service:** auth-service.
- **Code:** `admin_user_service.py:236-247` (`lock_for_deletion`); `account_deletion_service.py:174-202` (`_create`).
- **Evidence:** Both read the user and the open request without a row lock, so both can succeed. Only avatar and identity deletion check again for a cancellable request (`_refuse_before_deleting`, `:211`).
- **Reproduction:** Run both transactions so that each reads before the other commits.
- **Impact:** Other services' data could be cleaned while the user still holds a request they can cancel.
- **Fix:** Lock the user row first in both functions.
- **Tests:** Concurrent request and lock: exactly one wins.
- **Approval:** None beyond the normal fix approval.

### AD-11: A stuck manual delete cannot be abandoned

- **Severity / type:** Low. Missing functionality.
- **Service:** auth-service, admin-service.
- **Code:** `admin_user_service.py:181-194` (`restore`); `clear_deletion_requested` is called only when a self-service request is lifted (`account_deletion_service.py:164`).
- **Evidence:** The lock can end only with identity deletion. Restore refuses a locked account.
- **Reproduction:** Lock an account, then have the propagation step fail repeatedly.
- **Impact:** A user locked by mistake cannot sign in, even if nothing was deleted yet. Only a manual database change helps.
- **Fix:** Add an audited release that works only when no cleanup step has run.
- **Tests:** Release before cleanup; refused after any cleanup.
- **Approval:** Owner.

### AD-12: Enforcement settings are missing from payment and reference docs

- **Severity / type:** Low. Documentation gap.
- **Service:** payment-service, docs.
- **Code:** `payment-service/.env.example` (no `ACCOUNT_RESTRICTION_*`); `docs/operations/configuration-reference.md` (no entry); `account_restrictions.py:5,45` (still says "six services").
- **Evidence:** The other six services list the settings. Payment was added later as the seventh.
- **Reproduction:** Build the payment environment from its example file. Enforcement stays off.
- **Impact:** Safe but confusing: every deletion is refused until someone finds the missing setting.
- **Fix:** Add the settings and correct the text.
- **Tests:** A check that every gated service's example file lists them.
- **Approval:** None.

### AD-13: One administrator can delete an account alone

- **Severity / type:** Informational. Owner decision.
- **Service:** admin-service.
- **Code:** `admin-service/app/api/v1/users.py`, `deletion_requests.py`; `users.hard_delete` and `users.deletion_requests.review` are held by super admins only.
- **Evidence:** No second approval exists for a hard delete. Self-service requests are approved automatically when nobody decides, by design.
- **Reproduction:** Hard delete a user as a single super admin.
- **Impact:** One compromised or mistaken super admin can start an irreversible deletion. Two-person approval exists only for GMB fix resolution.
- **Fix:** Decide whether hard delete needs a second approver.
- **Tests:** If adopted: the requester cannot approve.
- **Approval:** **Owner.**

### Data cleanup and retention matrix

"Open" means no period is set in code (AD-01).

| Data | On deletion | Period | Reachable afterwards | Notes |
|---|---|---|---|---|
| User record, sessions, avatar | Deleted | Immediate | No | Identity last; avatar deletion is strict |
| Deletion request and events | Kept; contact data encrypted, removed after the final notice | Open | Admin only | Evidence of the request |
| Login attempts | Kept in plain text | None | Admin/database | AD-07 |
| Deleted-user marker in auth | Kept | 24 h by default | Internal | Keeps the id restricted |
| Google tokens | Revoked at Google, blanked locally | Immediate | No | Failure blocks the step |
| GMB accounts and locations | Kept, identity detached | Open | No owner | A new sign-up cannot inherit them |
| Photos and MinIO objects | Rows kept; copies removed only for published/removed | 30 days for those; others none | No owner | PH-03, PH-04 |
| Reviews, replies, posts, AI proposals, audits | Kept | Open | No owner | Content already on Google stays there |
| Fix history | Kept; content cleared | Content 30 days; metadata 365 days; protected rows forever | Admin only | AD-04 |
| Review collector: customers, private feedback | Kept; collection stopped | Open | Admin only | Third-party personal data |
| Instagram, WhatsApp, automations | Deleted | Immediate | No | Meta token is not revoked (no such call in the integration) |
| Webhook events | Deleted once | None for later events | Admin/database | AD-02 |
| Payments, invoices, paid subscriptions | Kept | Open | Admin only | Legal basis to be confirmed |
| Unpaid subscriptions, overrides | Deleted | Immediate | No | After mandates are cancelled |
| Usage, analytics, notifications | Deleted; hashed marker kept | Marker: open | No | Marker blocks late events |
| Admin audit logs | Kept | Open | Admin only | Holds ids, not free text |

---

## 6. Seven enforcement requirement verification matrix

### Where the seven come from

The documentation does not contain a numbered list called "seven requirements". The exact set is defined in two places that agree:

- **Code:** `RESTRICTION_GATED_SERVICES`, `admin-service/app/services/deletion_plan.py:80-92`.
- **Runbook:** `docs/operations/runbook.md` (H1 rollout step 3, "The seven gated services").

The requirement for each service, as documented: run with enforcement enabled, answer the status probe with `enabled: true, ready: true` before any deletion runs, and refuse or postpone its actions for a restricted account, treating an unknown state as "not allowed". Older documents say "six" because payment was added on 2026-11-25.

If the owner meant a different list of seven, this section needs to be redone against that list.

### Common to all seven

| Question | Answer |
|---|---|
| Contract | `GET /api/v1/internal/account-restrictions/status`, admin credential required |
| Database state | Table `account_restriction_snapshot`, one row, in each service's own schema |
| Does the orchestrator invoke it? | Yes: worker preflight each pass; manual path also re-checks that the user is `RESTRICTED` in each service |
| Does a failure stop the deletion? | Yes: no start and no cleanup; alert `RESTRICTION_ENFORCEMENT_UNCONFIRMED` |
| Retry | Automatic on the next pass; nothing to re-arm |
| Crash recovery | The snapshot is stored; after a restart it is reused only if fresh, otherwise refetched |
| Is completion verified? | Partly. Enforcement is confirmed by the API process only (AD-03). Cleanup steps count as complete on HTTP 200; the returned details are stored but not checked |

### Per service

| # | Service | Enforcement in code | Cleanup repeat-safe? | Tests present | Verdict |
|---|---|---|---|---|---|
| 1 | automation | No match for a restricted owner (`automation_service.py:284`); create, update, publish and template writes gated. Unknown is passed on, and Instagram then blocks it | Yes | `test_account_restriction_enforcement`, `test_automation_routes_deletion_restriction` | **PASS**, subject to AD-03 |
| 2 | instagram | Single guard before every Meta call (`meta_call_guard.py:44`); connect, callback, refresh, media sync and three workers | Yes; Meta unsubscribe is best-effort | Four files covering connect, workers, guard, purge | **PASS**, subject to AD-03 |
| 3 | notification | Excluded in the send query (`delivery_dispatch_service.py:77`); preferences and device tokens gated; late events dropped | Yes | Four files including late events | **PASS WITH LIMITATION** (AD-09) |
| 4 | review | Public page closed or 503 when unknown (`campaign_resolver.py:66`); console writes gated | Yes; retention step refuses while collection is active | Collector, gate, console and purge tests | **PASS** |
| 5 | whatsapp | Excluded in the send query (`whatsapp_outbound_worker.py:906`); connect and message send gated | Yes; cache cleared first | Connect and outbound worker tests | **PASS WITH LIMITATION** (AD-09) |
| 6 | gmb | Owner actions, OAuth, all workers, fix executor gated | Yes; Google revocation must be confirmed | Six files | **PASS WITH LIMITATION** (XS-02, AD-08) |
| 7 | payment | Six billing routes; webhooks refuse activation and cancel the mandate with the provider; plan-change worker | Yes; cancellation verified by re-reading the provider | Restriction, billing and unknown-state tests | **PASS WITH LIMITATION** (AD-12) |

Routes left open on purpose only reduce activity or read data: disconnect, pause, cancel, revoke consent, reject, mark as read.

These verdicts come from reading the code and tests. The database-backed tests were not run here.

---

## 7. Services Auto-Fix findings

### Safety requirements verified in code

| Requirement | Result | Where |
|---|---|---|
| Both flags needed to write | Verified | `service_kind.py` (`enabled`) |
| Every existing service is sent back unchanged | Verified; merge re-checks its own output | `service_merge.py` (`merge`, `_verify`) |
| Add only; fill only empty descriptions | Verified | `service_merge.py` |
| At most 10 additions per fix | Verified in three places | API, validator, merge |
| Full-list fingerprint checked at proposal, approval and before writing | Verified | `service_proposals.py`, `service_merge.py:290` |
| Dry run before the real write | Verified | `executor.py` (`_execute`) |
| Marker committed before the write; one write per approval | Verified | `executor.py` (`_start_write`) |
| Ambiguous result is only read, never resent | Verified | `executor.py` (`reconcile`) |
| Approval bound to owner, version, list, exact proposal and consent text | Verified | `service_proposals.py:704` |
| Restricted or changed owner stops execution | Verified | `executor.py` (`_context`) |
| One write at a time per Google profile across accounts | Verified; row lock, advisory lock and unique indexes | `executor.py` (`claim_due`) |
| Monthly AI limit is atomic | Verified | `service.py` (`_reserve_and_insert`) |
| Two-person manual resolution | Enforced, but identities are not authenticated | SEC-02, SEC-03 |

### SF-01: Edits already pending on Google are not checked before a write

- **Severity / type:** Medium. Missing safety check; the effect on Google is unverified.
- **Service:** gmb-service.
- **Code:** `service_merge.py:290` (`prepare_write`); `executor.py:606` (`_check_unresolved_writes`); `service_proposals.py` (`propose`, `approve`, `options`).
- **Evidence (probed):** With `hasPendingEdits: true` and an unchanged list, `prepare_write` returns a body and does not refuse. The pending check runs only when an earlier Sendlo write on that profile is unresolved. The options response does not mention pending edits either. Description fixes behave the same way.
- **Reproduction:** Change services directly on Google so the change is under review, then run an approved Sendlo fix.
- **Impact:** If Google's read omits the pending change, Sendlo replaces the whole list and could override the owner's own edit. Google's real behaviour here is not known.
- **Fix:** Treat pending edits as "wait" before any write, and tell the owner at proposal time. Confirm Google's behaviour in the planned live test (P3.10).
- **Tests:** Pending flag true, absent and false, at proposal, approval and execution.
- **Approval:** Product, for the wait behaviour.

### SF-02: A temporary problem ends outcome checking for good

- **Severity / type:** Medium. Known limitation ("F4").
- **Service:** gmb-service.
- **Code:** `executor.py:1161-1199` (`reconcile`) and `_context`.
- **Evidence:** While a sent write is being checked, any of these ends the fix as `FAILED`: account disconnected, account restricted, location data expired, profile not verified. All can be reversed. Reconciliation never resumes.
- **Reproduction:** Have a fix in `UNKNOWN`, request account deletion, let the worker run, then cancel the request.
- **Impact:** A change that is live on Google is shown as failed. The field may stay blocked until two administrators resolve it. Weekly token expiry makes disconnection likely.
- **Fix:** Keep reversible conditions in the unresolved state with a longer delay and an overall limit. End only for deletion or a change of owner.
- **Tests:** Each condition set and then cleared; the overall limit.
- **Approval:** Product, for the limit.

### SF-03: A missing flag from Google could block a profile permanently

- **Severity / type:** Medium. Unverified assumption, documented as P3.10.
- **Service:** gmb-service.
- **Code:** `executor.py` (`_checked_read`, `explicit_false`); staging runbook §3.3.
- **Evidence:** After administrators resolve a write as "not applied", the next write needs Google to send `hasPendingEdits: false` explicitly. Google may leave out false values, in which case the fix is requeued every 30 minutes until it expires.
- **Reproduction:** Return a read without the flag after such a resolution.
- **Impact:** That field on that profile can never be fixed through Sendlo again. This fails safe.
- **Fix:** Confirm the real response. If the flag is omitted, agree on other evidence, such as several unchanged reads over time.
- **Tests:** The agreed rule, and that "true" still blocks.
- **Approval:** Owner, plus a separately authorised live test.

### SF-04: A successful change can be reported as failed

- **Severity / type:** Medium. Accepted decision with an unverified effect.
- **Service:** gmb-service.
- **Code:** `service_merge.py` (`verify_readback`); `service_kind.py` (`mismatch_fails`).
- **Evidence (probed):** If Google returns the added service with only a `languageCode` filled in, the result is `MISMATCH`, which ends as `FAILED readback_mismatch`. This follows owner decision C: false failure is acceptable, false success is not.
- **Reproduction:** Add a custom service and have Google fill in a default value in the read-back.
- **Impact:** If Google normalises services routinely, most fixes will look failed although they worked.
- **Fix:** Measure real responses first. Then allow only specific, proven additions by Google.
- **Tests:** Each allowed difference; every other difference still fails.
- **Approval:** Owner, because it changes decision C.

### SF-05: AI proposals can outlast the proxy timeout

- **Severity / type:** Medium. Confirmed contract mismatch when the remote AI provider is used.
- **Service:** gmb-service, nginx.
- **Code:** `config.py:751` (60 s per AI chain); `service_proposals.py` (`MAX_AI_ATTEMPTS = 2`); `nginx.conf:70` (30 s).
- **Evidence:** One request may spend up to 120 s on AI plus several Google reads. Nginx gives up after 30 s.
- **Reproduction:** Use the remote provider with a slow response and request an AI description.
- **Impact:** The owner sees an error while the proposal is created and a monthly AI unit is used. Retrying without an idempotency key returns "already in progress".
- **Fix:** Return the proposal in `GENERATING` state at once and let the client poll, or set a suitable timeout for these routes.
- **Tests:** Slow provider; lost response followed by a replay.
- **Approval:** Product, if the API flow changes.

### SF-06: No metrics or alerts for fixes

- **Severity / type:** Medium. Missing functionality, already documented.
- **Service:** gmb-service, operations.
- **Code:** `gmb_fix_worker.py`; `executor.py` logs `gmb_fix.claims_refused`, `manual_resolution_required`, `readback_mismatch`.
- **Evidence:** Critical conditions are written to logs only. The worker health check shows only that the process is alive.
- **Reproduction:** Start the worker with an invalid resource key. Nothing is claimed and no alert is raised.
- **Impact:** Stuck or unresolved writes to customers' Google profiles go unnoticed.
- **Fix:** Alert on those events, on the age of unresolved fixes and on queue age.
- **Tests:** Each alert fires in a drill.
- **Approval:** Infrastructure.

### SF-07: Some changes by Google are labelled "reverted"

- **Severity / type:** Low. Known limitation ("F3").
- **Service:** gmb-service.
- **Code:** `executor.py:1202-1219` (`_recheck_pending`).
- **Evidence:** After a review, any list that is not exactly the approved one becomes `REVERTED_BY_GOOGLE`, including a list Google only adjusted.
- **Reproduction:** Finish a pending review with a slightly different list.
- **Impact:** The owner is told that Google rejected a change that may be live.
- **Fix:** Use "reverted" only when the original list is back; otherwise report a mismatch.
- **Tests:** Original, adjusted and unrelated lists.
- **Approval:** Product, for the wording.

### SF-08: A failed services fix cannot be retried

- **Severity / type:** Low. Missing functionality.
- **Service:** gmb-service.
- **Code:** `service.py` (`retry` calls `_require_description`); `service_fix.py` schema (`"retry": False`).
- **Evidence:** When temporary errors use up all attempts before anything was sent, a description fix can be retried but a services fix cannot.
- **Reproduction:** Return three rate-limit errors.
- **Impact:** The owner must create a new proposal, which can use another AI unit. The API reports this correctly.
- **Fix:** Allow a retry when no write was ever started, with the same checks as approval.
- **Tests:** Retry allowed only without a started write; list changed since approval.
- **Approval:** Product.

### SF-09: Small gaps in the request contract

- **Severity / type:** Low. Confirmed behaviour.
- **Service:** gmb-service.
- **Code:** `service_proposals.py` (`propose`, `is_replay`); `audit_fixes.py:37`; `config.py:764`.
- **Evidence:** Three points:
  - An idempotency key is tied to the action, not to the content. A different selection with the same key returns the old proposal.
  - Two simultaneous requests with the same key give one of them `FIX_ALREADY_ACTIVE`, not a replay.
  - `GMB_FIX_CREATE_RATE_LIMIT_PER_MINUTE` has no effect, because the route uses a fixed limit of 10.
- **Reproduction:** Repeat a request with a changed body and the same key.
- **Impact:** Client confusion; operators may believe they changed a limit. Approval still shows and confirms the exact content.
- **Fix:** Store a request fingerprint as photos do, re-read after a collision, and use the setting.
- **Tests:** Changed body gives a conflict; concurrent same key gives a replay.
- **Approval:** None beyond the normal fix approval.

### SF-10: An approval can run weeks later

- **Severity / type:** Low. Product decision.
- **Service:** gmb-service.
- **Code:** `service_proposals.py:704` (`approve`); `executor.py` (`schedule_services`).
- **Evidence:** An approval has no expiry of its own. It stays valid until the content window ends, up to 30 days after creation. Approving needs only the services flag, so approvals can collect while execution is off and then all run when it is turned on.
- **Reproduction:** Approve with only the services flag on, then enable the second flag two weeks later.
- **Impact:** Owners may be surprised by a late change. The list must still match exactly, so nothing is overwritten.
- **Fix:** Add an approval age limit, or refuse approval while execution is off.
- **Tests:** Old approval expires; new approval runs.
- **Approval:** Product.

### SF-11: Database locks are held during Google calls

- **Severity / type:** Low. Accepted trade-off.
- **Service:** gmb-service.
- **Code:** `executor.py` (`_load_claimed`, `execute`); `service_proposals.py:704` (`approve`).
- **Evidence:** A row lock and a database connection stay open through several Google requests. This also protects against double execution.
- **Reproduction:** Slow Google responses during several approvals.
- **Impact:** Connection pool pressure under load, and an account deletion waits for a running fix.
- **Fix:** Keep for now. Measure under load, and set statement and request limits.
- **Tests:** Load test with slow Google responses.
- **Approval:** None.

---

## 8. Cross-system findings

### The ten interactions

| # | Interaction | Result |
|---|---|---|
| 1 | Deletion while photo jobs are pending | Safe. Queued photos become `FAILED ACCOUNT_DELETED`; an active upload is left to the worker and cannot use revoked credentials. Short window: XS-02 |
| 2 | Deletion while services fixes are pending | Safe. Open fixes are cancelled with history; running ones fail their checks; an unknown outcome stays recorded as unknown |
| 3 | Deletion of objects used by unfinished jobs | Safe. Account deletion removes no GMB objects, and local delete is refused while uploading. Gap: PH-03 |
| 4 | Worker retries after a restriction | Safe in each worker checked, provided the worker runs with enforcement on (AD-03) |
| 5 | Location ownership changes during execution | Fixes: safe, the owner is compared. Automations and photos: **not safe** (XS-01) |
| 6 | Cross-account access | Safe. All owner reads join through the current account; foreign ids return 404 |
| 7 | Retention or deletion of audit history | Conflict between protection and erasure (AD-04); no periods (AD-01) |
| 8 | Shared credentials and internal trust | **Weak** (SEC-02, SEC-03) |
| 9 | Locking and concurrency | Sound for fixes, photos and the saga; small races in AD-08 and AD-10 |
| 10 | OAuth revocation and token expiry | Expired grants retire the account correctly. Gap on disconnect: XS-03 |

### XS-01: Automation consent moves to a new owner with the Google account

- **Severity / type:** High. Confirmed bug.
- **Service:** gmb-service.
- **Code:** `gmb_account_repository.py:31-92` (`upsert_by_google_user_id`), `:120-122` (`disconnect`); `gmb_location_repository.py:180-212` (due-for-automation query); consent models' `granted_by_user_id`.
- **Evidence:** When a Google account is disconnected, any other Sendlo user who signs in with the same Google identity takes over the same row with all its locations. Disconnecting does not revoke consents, and the due-for-automation query checks only that a consent exists for the location. `granted_by_user_id` is stored but never compared with the current owner. The code's own rule says "OAuth authorization alone is never treated as automation consent" (`gmb_reply_generation_service.py:1391-1393`).
- **Reproduction:** User A turns on automatic replies, then disconnects or lets the token expire. User B connects the same Google account. Automatic replies resume under B with A's consent.
- **Impact:** Public replies and posts are published without the current owner's consent. B also sees A's drafts, photos, business context and audit history. Expired tokens disconnect accounts automatically, so no deliberate disconnect is needed. Accounts removed by deletion are not affected, because their Google identity is detached. Fixes are not affected either.
- **Fix:** When the owner changes, revoke consents, disable automations and cancel schedules and queued photos in the same transaction. Also compare the consent's grantor with the current owner before acting. Decide whether history should transfer.
- **Tests:** Takeover after disconnect and after expiry, for replies, posts, series, schedules, photos; same-owner reconnect keeps everything.
- **Approval:** **Product**, for what transfers.

### XS-02: A photo can be created just after a restriction

- **Severity / type:** Low. Accepted limitation.
- **Service:** gmb-service.
- **Code:** `location_photo_worker.py:109-119` (`_run_one`); `location_photo_service.py:686-712`.
- **Evidence:** Restriction is checked before the claim, then the file is uploaded and `media.create` is called without another check. Automated replies do have a final check.
- **Reproduction:** Restrict the account during a slow byte upload.
- **Impact:** One photo may be published seconds after the restriction.
- **Fix:** Check again just before committing the marker, and requeue if not allowed.
- **Tests:** Restriction between upload and create.
- **Approval:** None beyond the normal fix approval.

### XS-03: Disconnecting can leave Google access active

- **Severity / type:** Medium. Security weakness.
- **Service:** gmb-service.
- **Code:** `oauth_service.py:187-202` (`disconnect`); `gmb_account_repository.py:120-122`.
- **Evidence:** Disconnect asks Google to revoke only the access token, which lasts about an hour, and ignores a failure. The refresh token is not revoked directly and stays stored. Account deletion does this correctly by revoking the refresh token and requiring confirmation.
- **Reproduction:** Disconnect an account more than an hour after its last refresh.
- **Impact:** The owner believes access ended, but a working refresh token remains in the database.
- **Fix:** Revoke the refresh token first, remove both tokens locally, and retry an unconfirmed revocation.
- **Tests:** Expired access token; Google unavailable; already revoked.
- **Approval:** None beyond the normal fix approval.

---

## 9. Security findings

Authorisation is consistent on the routes reviewed, and no cross-owner access (IDOR) was found. Internal routes require a credential and are not exposed by nginx. Purge and fix logs contain counts and ids, not content.

### SEC-01: IP rate limits can be bypassed with a header

- **Severity / type:** High. Security weakness.
- **Service:** all 12 API services, nginx.
- **Code:** every service `Dockerfile` (`--proxy-headers --forwarded-allow-ips=*`); `infra/nginx/conf.d/sendlo.conf:106`; `shared-lib/sendlo_shared/redis/rate_limit.py`.
- **Evidence (probed):** Nginx appends the real address to whatever `X-Forwarded-For` the client sent. With `*`, uvicorn trusts the first entry. For `1.2.3.4, 203.0.113.9` it returned `1.2.3.4`, the value chosen by the client.
- **Reproduction:** Send each request with a different `X-Forwarded-For` value.
- **Impact:** Bypasses every IP limit: sign-in, OTP per IP, deletion, photos and AI proposals. It also falsifies IP addresses in login history. Any other proxy in front of nginx in production was not checked.
- **Fix:** Have nginx overwrite the header with `$remote_addr` (or use a trusted real-IP setup), and limit trusted proxies in uvicorn. Use the user id for signed-in routes.
- **Tests:** Forged header is ignored, through the real proxy chain.
- **Approval:** **Infrastructure.**

### SEC-02: One credential opens every internal route

- **Severity / type:** High. Security weakness, documented as an open prerequisite.
- **Service:** all.
- **Code:** `shared-lib/sendlo_shared/security/service_credential.py:50-107`.
- **Evidence:** All services share `ADMIN_SERVICE_CREDENTIAL`. The caller names itself in a header, and the administrator id in `X-Admin-User-ID` is accepted as given.
- **Reproduction:** From any service, call another service's purge route with that credential and any administrator id.
- **Impact:** A breach of one service allows data purges everywhere, and false administrator names in audit records. The two-person rule proves only that two different ids were sent.
- **Fix:** Give each caller its own credential with allowed routes, and have admin-service sign the administrator's identity.
- **Tests:** Wrong caller refused; forged or replayed identity refused.
- **Approval:** **Infrastructure and owner.**

### SEC-03: The application connects as a database superuser

- **Severity / type:** High. Security weakness, documented as an open prerequisite.
- **Service:** all; affects GMB fix protection most.
- **Code:** `docker-compose.yml:59` (`POSTGRES_USER: sendlo`); migration `d8a3f5c2e917` docstring.
- **Evidence:** Every service uses the role that owns all tables. The migration itself states that this role can disable its own protection triggers.
- **Reproduction:** Using a service's connection, disable a trigger or read another service's schema.
- **Impact:** SQL injection or a leaked connection string in one service exposes all data and removes the append-only guarantees.
- **Fix:** One limited role per service and schema, with a separate role for migrations.
- **Tests:** Each role is refused on other schemas and on changing triggers.
- **Approval:** **Infrastructure.**

### SEC-04: Credential files are committed to git

- **Severity / type:** High. Security weakness, previously recorded.
- **Service:** repository.
- **Code:** two Apple `AuthKey_*.p8` files and one Firebase admin SDK JSON file under `secrets/`.
- **Evidence:** `git ls-files` lists them as tracked. They were not opened, and whether they still work was not tested.
- **Reproduction:** Clone the repository.
- **Impact:** Anyone with repository access, now or through old copies, may hold push and Firebase credentials.
- **Fix:** Rotate them first, then remove them from the repository, use a secret store and add secret scanning. Deleting the files alone does not remove them from history.
- **Tests:** Secret scanning in CI.
- **Approval:** **Owner.**

### SEC-05: OTP attempt limit can be exceeded with parallel requests

- **Severity / type:** Medium. Security weakness.
- **Service:** auth-service.
- **Code:** `otp_service.py:102-118` (`verify`).
- **Evidence:** The attempt count is read, increased and written back in separate steps, so parallel wrong guesses can all read the same value. Each wrong guess also resets the five-minute lifetime.
- **Reproduction:** Send many wrong codes at once and compare the number accepted with the limit of five.
- **Impact:** More guesses per code than intended. Combined with SEC-01, the IP limit does not help. The web deletion flow relies on this check. The practical gain was not measured.
- **Fix:** Count attempts atomically in Redis and keep the original expiry.
- **Tests:** 100 parallel wrong codes allow at most five checks; lifetime does not extend.
- **Approval:** None beyond the normal fix approval.

### SEC-06: The deletion page can reveal whether an account exists

- **Severity / type:** Low. Security weakness.
- **Service:** auth-service.
- **Code:** `account_deletion_service.py:259-265` (`public_request_otp`); `otp_service.py:61-66`.
- **Evidence:** An unknown address always gets the same quiet answer. A known address gets a rate-limit error on a second request within 60 s.
- **Reproduction:** Request a code twice for a known and an unknown address.
- **Impact:** An attacker can test which emails or phones have accounts.
- **Fix:** Apply the same cooldown to unknown addresses, or return the same answer in both cases.
- **Tests:** Identical responses for known and unknown addresses.
- **Approval:** None beyond the normal fix approval.

### SEC-07: A rate limit can get stuck

- **Severity / type:** Low. Confirmed bug, rare.
- **Service:** shared-lib.
- **Code:** `shared-lib/sendlo_shared/redis/__init__.py:54-62` (`is_rate_limited`).
- **Evidence:** The counter is increased and given its expiry in two separate commands. If the process stops in between, the counter never expires.
- **Reproduction:** Interrupt between the two commands.
- **Impact:** That user, IP or location stays limited until the key is removed. For GMB fixes, the affected location would stop executing.
- **Fix:** Use one atomic script, or set the expiry whenever it is missing.
- **Tests:** Failure between the steps recovers.
- **Approval:** None.

### SEC-08: API documentation is public

- **Severity / type:** Informational.
- **Service:** nginx.
- **Code:** `sendlo.conf:443-537` (`/docs` and `/openapi.json` for 12 services).
- **Evidence:** The pages are proxied without sign-in and list internal routes.
- **Reproduction:** Open `/gmb/docs` on the public host.
- **Impact:** Helps an attacker map the system. It does not give access.
- **Fix:** Restrict to a private network or disable in production.
- **Tests:** Not reachable publicly.
- **Approval:** Infrastructure.

---

## 10. Test coverage gaps

### Scenario coverage

"Yes" means a test for it exists in the repository, not that it was run here.

| Scenario | Photos | Account deletion | Services fix |
|---|---|---|---|
| Unauthorised user | Yes | Yes | Yes |
| Wrong account or location | Yes | Yes | Yes |
| Duplicate request | Yes | Yes | Yes |
| Concurrent request | Yes | Yes; **not** request against admin lock | Yes; **not** two requests with the same key |
| Worker crash | Yes (takeover) | Yes | Yes |
| Database rollback | Partial | Yes | Yes |
| MinIO unavailable | Upload only; **not in the worker** | Yes (avatar step) | Not applicable |
| Google timeout | Yes | Yes (revocation fails) | Yes |
| Google 401 and refresh | Yes | Not applicable | Yes |
| Google 429 / 5xx | Yes; **no very long delay** | Partial | Yes |
| Ambiguous Google write | Yes | Counted in the report | Yes |
| Read-back mismatch | Not applicable | Not applicable | Yes |
| Partial deletion | Not applicable | Yes | Yes (open fixes) |
| Retried deletion | Not applicable | Yes | Yes |
| Retention sweep | Published and removed only | **No** (no erasure exists) | Yes |
| Cross-account isolation | Yes | Yes | Yes |
| Owner change after disconnect | **No** | Not applicable | Yes |

### Missing tests by priority

| ID | Missing test | Covers |
|---|---|---|
| T-01 | Owner change with active consents, schedules and queued photos | XS-01 |
| T-02 | MinIO outage during publishing, then recovery | PH-01 |
| T-03 | Re-upload after each terminal status | PH-02 |
| T-04 | Forged `X-Forwarded-For` through the real proxy | SEC-01 |
| T-05 | Worker with enforcement off while its API reports on | AD-03 |
| T-06 | Webhook event after account deletion | AD-02 |
| T-07 | Pending Google edits before an ordinary write | SF-01 |
| T-08 | Reversible failure during reconciliation, then recovery | SF-02 |
| T-09 | Parallel OTP guesses | SEC-05 |
| T-10 | Orphaned object sweep and per-status retention | PH-03, PH-04 |

### CI gaps

- **Migration and trigger tests are skipped in CI.** They need `SENDLO_TEST_MIGRATION_DB_URL`, which `ci.yml` does not set. The triggers that protect fix history are therefore never tested automatically.
- **Photo storage tests against real MinIO are skipped.** They need `SENDLO_TEST_MINIO_ENDPOINT`, also not set.
- The CI result for the audited commit was not checked.

### Commands run in this audit

| Check | Result |
|---|---|
| Nine GMB test files (merge, validation, Google client, fix units, kinds, resource key, photo normaliser, photo boundary, media client) | 499 passed; 8 errors, all "connection refused" for the database |
| Three admin-service deletion test files | 3 passed; the other 40 stopped on the same refused connection |
| Local probes | Forwarded header, image timing, pending-edit check, read-back difference |

Database, Redis and RabbitMQ addresses were set to a closed local port, and Python cache writing was off.

---

## 11. Deployment prerequisites

Several items come from `GMB_AUTOFIX_P2_P3_DEPLOYMENT_READINESS.md`. Nothing in the repository shows that they were resolved. Server state was not checked.

### Before any staging deployment (flags off)

| # | Prerequisite | Who decides |
|---|---|---|
| 1 | A hosted staging environment with its own database, storage, secrets and test providers. The existing documents say none exists | Infrastructure, owner |
| 2 | Agreement on release scope. `main` also carries the hard-delete changes and other work, not only GMB | Owner |
| 3 | Actual migration state of the target database, read with authorisation. The earlier audit counted 20 migrations in this release | Infrastructure |
| 4 | Compose overlay and credential plan, including Redis authentication | Infrastructure |
| 5 | Green CI for the exact commit, and one run of all migration tests on a disposable database | Engineering |
| 6 | Backup and a tested restore | Infrastructure |

### Before enabling each feature

| Feature | Extra conditions |
|---|---|
| Photos | PH-01, PH-02, PH-05 and XS-01 fixed; `GMB_LOCATION_PHOTOS_ENABLED` first on a test profile; a frontend that sends idempotency keys |
| Account deletion | AD-01 and AD-02 decided; AD-03 and AD-05 closed or covered by a signed checklist; enforcement on in all seven services **and their workers**; full staging run including failures |
| Services fix | SF-01 and SF-02 fixed; live Google test (P3.10); database roles (SEC-03); authenticated administrators (SEC-02); privacy review; alerts (SF-06); two trained resolvers; Google OAuth app published, because tokens in testing mode expire after seven days |

### Decisions needed

| Decision | Who | Related |
|---|---|---|
| Retention period and legal basis for each data class | **Legal, owner** | AD-01, PH-04 |
| Keeping or hashing login identifiers | **Legal, owner** | AD-07 |
| Handling of messages received after deletion | **Legal, owner** | AD-02 |
| Erasure of protected fix history | **Legal, owner** | AD-04 |
| What a new owner of a Google account may see and inherit | **Product** | XS-01 |
| Second approver for hard delete | **Owner** | AD-13 |
| Refund rules for accounts deleted mid-period | **Owner, legal** | Not defined in code |
| Rotation of committed credentials | **Owner** | SEC-04 |

---

## 12. Recommended remediation plan

Each phase needs the owner's approval before work starts.

| Phase | Work | Findings | Result |
|---|---|---|---|
| 0. Urgent, independent of release | Rotate committed credentials; correct proxy headers; atomic OTP limit | SEC-04, SEC-01, SEC-05 | Closes the issues most likely to affect the live system |
| 1. GMB correctness | Stop consent transfer; storage outage handling; re-upload rule; non-blocking image processing; full disconnect | XS-01, PH-01, PH-02, PH-05, XS-03 | Photos can go to controlled staging |
| 2. Deletion safety | Worker enforcement check; startup guard; longer wait; row locks; accurate report; missing settings | AD-03, AD-05, AD-06, AD-08, AD-10, AD-12 | Deletion can be tested in staging |
| 3. Fix safety | Pending-edit check; recoverable reconciliation; clear labels; request contract; alerts | SF-01, SF-02, SF-05, SF-06, SF-07, SF-09 | Ready for a supervised live test |
| 4. Retention | Webhook retention; erasure job; orphan and status sweeps; login history | AD-01, AD-02, AD-04, AD-07, PH-03, PH-04 | Needs the legal decisions first |
| 5. Platform security | Separate service credentials; signed administrator identity; limited database roles | SEC-02, SEC-03 | Required before services fixes are enabled |
| 6. Staging validation | Build staging; migrate; failure drills; live Google test on a test profile | SF-03, SF-04, section 11 | Evidence for a production decision |
| Later | Remaining Low and Informational items | PH-06 to PH-09, AD-09, AD-11, AD-13, SF-08, SF-10, SF-11, XS-02, SEC-06 to SEC-08 | Can follow the first release |

Phases 0 to 3 can start without legal input. Phase 4 cannot be designed fully until retention is decided.

---

## Final verdicts

| # | Area | Verdict | Conditions or reason |
|---|---|---|---|
| 1 | GMB Photos | **READY WITH CONDITIONS** | Controlled staging only, on a test profile, after PH-01, PH-02 and PH-05. Not for real owners until XS-01 is fixed |
| 2 | Account Deletion | **NOT READY** | AD-01 and AD-02 need decisions; AD-03 and AD-05 leave enforcement partly unproven |
| 3 | Services Auto-Fix | **NOT READY** | Never run against real Google; SF-01 and SF-02 open; activation prerequisites unmet. Deploying with flags off is low risk |
| 4 | Cross-system reliability | **NOT READY** | XS-01 publishes without the current owner's consent |
| 5 | Security | **NOT READY** | SEC-01 to SEC-04 |
| 6 | Staging deployment | **NOT READY** | No staging environment; release scope and migration state unresolved |
| 7 | Production deployment | **NOT READY** | All staging blockers, plus no staging evidence |

No fix described here has been started. All work waits for the owner's review and explicit approval.
