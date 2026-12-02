# GMB services fixes (P3): staging runbook

Status: **staging preparation only.** This runbook describes how services fixes behave and how to observe them.
It does **not** authorise staging access, production access, a deployment, a flag change, a migration, a
backfill, or any live Google write. Each of those needs its own explicit owner approval. Enabling the feature in
staging is the separately gated P3.10 release step.

Scope: `SERVICE_ITEMS` fixes, which add owner-approved services to a Google Business Profile and fill missing
service descriptions, executed by `gmb-fix-worker`. The P2 description fixes are covered by
[runbook §5.2](runbook.md#52-gmb-description-fixes-gmb-fix-worker-gmb-autofix-p2). Code: `gmb-service/app/services/fix/`
(`executor.py`, `service_kind.py`, `service_merge.py`, `service_proposals.py`) and
`gmb-service/app/workers/gmb_fix_worker.py`. Design record:
[P3 implementation notes](../audits/AI_GMB_AUTOFIX_P3_IMPLEMENTATION_NOTES.md).

**Monitoring:** there are **no metrics and no alerts** for fixes. Everything below relies on **manual log
watching** and read-only database queries.

## 1. The two flags

Both default to `false`. Settings are read once per process (`get_settings()` is cached), so a change takes effect
only when the `gmb-service` API and the `gmb-fix-worker` processes are restarted.

| Flag | Role |
|---|---|
| `GMB_FIX_ENABLED` | The P2 master gate. Off: the worker makes **no Google call at all**. It runs only the retention sweeps: proposal expiry, content clearing at 30 days or less, metadata deletion at 12 months, and dead-lease recovery. On: P2 description fixes execute and reconcile. Never enables services fixes by itself. |
| `GMB_SERVICES_FIX_ENABLED` | The P3 gate. Needed for the services API: options, create proposal and approve. With it off those routes return `409 SERVICES_FIX_DISABLED`. Never enables description fixes or the worker by itself. |

| `GMB_FIX_ENABLED` | `GMB_SERVICES_FIX_ENABLED` | Services API | Services scheduling, execution (writes) and reconciliation (reads) |
|---|---|---|---|
| false | false | off | off |
| false | true | on (owners can propose and approve; nothing is sent) | off |
| true | false | off | off (P2 description fixes run normally) |
| true | true | on | on |

Execution re-checks both flags immediately before any Google call. Neither flag can enable the other.

## 2. Kill switch: what turning a flag off does and does not do

Set `GMB_SERVICES_FIX_ENABLED=false` to stop services fixes only, or `GMB_FIX_ENABLED=false` to stop every fix
kind. Then restart both processes. This needs approval like any flag change.

**Stops** for services fixes:
- scheduling of approved fixes: `APPROVED` fixes stay `APPROVED`, unscheduled;
- claiming and execution, so no new Google write starts;
- **reconciliation**, so `UNKNOWN` and `ACCEPTED_PENDING_GOOGLE` fixes are no longer read;
- the services API.

**Does not stop:**
- **Retention sweeps continue** in every flag state:
  - content (the stored Google list and approved change) is cleared 30 days after the proposal was created, **including for fixes that are `UNKNOWN` or `ACCEPTED_PENDING_GOOGLE`**;
  - an `APPROVED` fix whose content expires becomes `EXPIRED content_expired` (nothing was ever sent).
- **A write already in flight.** A process that hasn't restarted still runs with the old settings. After the
  restart, an `EXECUTING` fix whose write had started becomes `UNKNOWN lease_expired` and is resolved by reading
  only.

Consequence: a fix left `UNKNOWN` or `ACCEPTED_PENDING_GOOGLE` while the switch is off may lose its content.
When reconciliation resumes, such a fix ends `FAILED outcome_unverifiable_content_expired` without another Google
call (§4). It is **never** reported as applied and never as "not applied".

## 3. Finding and inspecting fixes (read-only)

Use a read-only database session against the `gmb` schema. Every query below is a `SELECT`. **Do not run
`UPDATE` or `DELETE` on these tables.** **Do not copy `before_value`, `proposed_value` or `approved_value`**
(Google Content, retention-limited) into tickets, chats or logs. Refer to fixes by `id`.

```sql
-- All services fixes by state
SELECT status, failure_code, count(*)
FROM gmb.gmb_audit_fixes WHERE fix_kind = 'SERVICE_ITEMS'
GROUP BY status, failure_code ORDER BY status, failure_code;

-- One fix (no Content columns)
SELECT id, user_id, gmb_location_id, check_id, status, version, attempt_count, next_attempt_at,
       approved_at, consent_text_version, google_request_started_at, failure_code, failure_retryable,
       google_result_code, applied_at, readback_checked_at, pending_recheck_until,
       content_expires_at, content_cleared_at, completed_at, updated_at, before_hash
FROM gmb.gmb_audit_fixes WHERE id = :fix_id;

-- Its full history (append-only, value-free)
SELECT created_at, from_status, to_status, actor, code
FROM gmb.gmb_audit_fix_events WHERE fix_id = :fix_id ORDER BY created_at;
```

| Status | What it means | Write sent? | What happens next |
|---|---|---|---|
| `APPROVED`, `next_attempt_at` NULL | Owner consented; not scheduled yet (both flags needed). | No | The worker schedules it (`services_scheduled` event). |
| `APPROVED`, `next_attempt_at` set | Due or waiting to retry. | No (unless the `write_already_started` guard fires) | Claimed by the worker — not while the location is busy (§3.1): then it simply waits, unchanged and still due. |
| `EXECUTING` | Claimed by a worker (lease `GMB_FIX_CLAIM_TTL_SECONDS`). | Maybe, if `google_request_started_at` is set | Finishes, or the lease expires. If no write started: back to `APPROVED`, or `FAILED attempts_exhausted` once attempts run out. If a write started: `UNKNOWN`. |
| `UNKNOWN` | A write was sent and the outcome isn't known yet (`ambiguous_write`, `readback_failed`, `readback_unchanged`, `lease_expired`, `write_already_started`). | Yes | Read-only reconciliation: first read about a minute later, then every 1 h, then every 6 h. An unchanged list 24 h after the write started ends `FAILED write_not_applied`. Never resent. |
| `ACCEPTED_PENDING_GOOGLE` | Google accepted the write and reports pending edits. `hasPendingEdits` covers the whole location, so an unrelated pending edit also keeps it here. | Yes | Read again (1 h, 6 h, then daily) for up to 30 days: `APPLIED`, or `FAILED pending_review_timeout`, or `REVERTED_BY_GOOGLE`. |
| `STALE` | The services list on Google changed since the proposal (fingerprint mismatch, `google_value_changed`), or another fix's write may already have replaced the list this one was approved against (`base_superseded`, §3.1). Nothing was overwritten. | No | The owner must make a new proposal. |
| `FAILED` | Terminal. **Read `failure_code`**: some codes mean nothing was sent, others mean the write may be live (§4). | Check `google_request_started_at` | None. Never retried automatically. |
| `APPLIED` | A read-back matched the expected list exactly, with no pending edits. | Yes | One re-audit is queued. |
| `REVERTED_BY_GOOGLE` | After `ACCEPTED_PENDING_GOOGLE`, Google stopped reporting pending edits and the list isn't the expected one. **Known limitation (audit finding F3, open):** this label is given to any such mismatch, so it may also be a change Google applied in an altered form, or one replaced by someone else — not necessarily a revert. | Yes | None. Never retried. Treat it like `readback_mismatch`: check manually (§5) and escalate (§6) before telling the owner it was reverted. |

### 3.1 One write per location at a time (enforced, P3.7.2)

Both kinds of fix replace a **whole field** on Google: services fixes the full `serviceItems` list, P2 description
fixes the full description. The worker therefore enforces, for every location:

- **While any fix of the location is `EXECUTING`**, no other fix of that location is claimed, whatever its field
  (the partial unique index `uq_gmb_audit_fixes_executing_location`, unchanged).
- **While a fix is `UNKNOWN` or `ACCEPTED_PENDING_GOOGLE`**, no other fix writing the **same field** of that location
  is claimed: its write may still land, or Google may still be reviewing it while showing the old value. Fixes of the
  other field go ahead (a pending services review never holds up a description fix, and vice versa).
- **Superseded base** (checked only once nothing blocks the fix). A fix approved against the same base value (same
  `before_hash`, same field, same location) as another fix whose write may be on Google — `APPLIED`, or `FAILED`
  with a code or history that doesn't rule the write out — goes `STALE` with code `base_superseded` **without
  reading or writing Google**. While that other fix is still `UNKNOWN` or `ACCEPTED_PENDING_GOOGLE`, the fix only
  waits: if the other write proves `write_not_applied`, it goes ahead normally. It doesn't count when that other fix
  had already finished before this fix last saw its base (services: at approval, which re-reads Google;
  descriptions: at proposal time), when its write never started, or when Google certainly didn't keep it
  (`write_not_applied`, `attempts_exhausted`, a definitive rejection of the write itself).

A blocked fix stays `APPROVED` and due; it isn't counted against the worker's batch and is claimed once the blocking
fix resolves. Claims take a short, non-waiting lock on the location row, so a busy location is skipped for that pass
rather than waited on. A worker that loses its execution between marking the write as started and sending it sends
nothing (`gmb_fix.claim_lost_before_write`): the lease sweep recovered it, its claim was replaced, or account
deletion cancelled it meanwhile.

Both kinds now resolve an unconfirmed write the same way (P3.7.4): when the read-back after a write still shows the
original value, the fix stays `UNKNOWN` (so the field stays blocked) and is only read again — `APPLIED` when the new
value appears, `FAILED write_not_applied` once it hasn't 24 h after the write started. A description fix used to be
requeued and sent again at that point, which let a second description fix of the location be overwritten by the
first one's late write.

**A waiting fix can expire before its turn.** Its own content window (≤ 30 days from its proposal) keeps running
while it waits. Behind an `UNKNOWN` services write it waits at most about 24 h; behind `ACCEPTED_PENDING_GOOGLE` it
can wait up to the 30-day review window, so it may become `EXPIRED content_expired` first. That is safe: nothing was
sent and nothing is retried. Recovery is a new proposal by the owner, once the blocking fix has finished, against the
field as it then is. A new AI proposal uses one AI proposal unit; an owner-written one doesn't. Don't revive the
expired fix by editing it (§7).

So approving several proposals for one location is safe: only one write per field is ever in flight, and a proposal
made against a list another write replaced ends `STALE` instead of overwriting it. Whether Google's read during a
pending review shows the pending list is still unverified; the rules above don't depend on it.

### 3.2 One write per Google profile, across Sendlo accounts (M2.4)

One Google profile can be connected through several Sendlo accounts (two users, one user with two Google logins, or
a deleted account and a later reconnect). Every rule in §3.1 applies per **Google profile**, not per Sendlo location
row:

- **Matching.** Another fix concerns the same profile when it is on the same location row, or its stored resource
  key matches the profile under any loaded secret version. A fix created before resource keys existed (no key) is
  matched by its location row only.
- **Claim lock.** A claim also takes a non-waiting, transaction-scoped advisory lock on the profile itself, so two
  workers can't claim fixes of one profile at the same moment, whatever account they belong to. The partial unique
  index `uq_gmb_audit_fixes_executing_resource` stays as the backstop.
- **Secrets.** If the resource-key configuration is invalid, or any stored key uses a secret version that isn't
  loaded, the worker claims **nothing** (`gmb_fix.claims_refused`, CRITICAL, every pass). Reconciliation of
  already-sent writes continues. Fix the configuration on every instance and restart.
- **Writes that can no longer be checked (W5).** A fix whose write may be on Google but which can't be reconciled
  any more blocks the same field of the profile. This covers `outcome_unverifiable_*`, `pending_review_timeout`, any
  `FAILED` reached from `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` (e.g. `account_deleted`) and `CANCELLED
  ACCOUNT_DELETED` from `UNKNOWN`. The block lasts until its gate: 24 h after its write started if it was never seen
  under Google review, otherwise its recorded `pending_recheck_until`. **With no deadline recorded, there is no gate
  and it blocks until an operator resolves it (M2.5).** After the gate:
  - a waiting fix whose base predates the W5 fix's end goes `STALE base_superseded`;
  - otherwise it is written only if its **own** fresh read shows its base value, the profile's identity and no
    pending edits. Pending edits requeue it for 6 h, and an ambiguous read requeues it for 30 min, in both cases
    without using an attempt and without writing. Past the W5 fix's escalation horizon (30 days after its write
    started, or its review deadline), `gmb_fix.manual_resolution_required` is logged and a
    `manual_resolution_required` event is recorded once on the W5 fix. Nothing is released.
- **Identity.** A fix whose location no longer points to the profile it was proposed for ends `FAILED
  resource_changed`; one whose location identity is invalid ends `FAILED location_identity_invalid`. Both happen
  without a Google call.
- **Resolution and retention (M2.5).** A W5 fix is settled only by a two-person manual resolution (§3.3). An
  unresolved W5 fix is never removed by the 12-month metadata retention: its Content is cleared at 30 days as usual,
  but its key, field, write marker, gates, status and events stay until it is resolved.

### 3.3 Manual resolution of a W5 fix (M2.5)

Use this when a W5 fix (§3.2) blocks a field and the worker can't settle it: typically after
`gmb_fix.manual_resolution_required`, a pending-origin fix with no recorded deadline, or an operator who already has
conclusive evidence. A resolution records a verified fact. It never calls Google, never re-sends, never creates a fix
and never claims or executes the waiting fix.

**Who.** Two different administrators, both holding admin-service's `gmb.fix_resolutions.resolve` permission (by
default only `SUPER_ADMIN`; a dedicated resolver role is a separate, explicit grant). Viewing needs
`gmb.fix_resolutions.read`. Each identity comes from that administrator's own admin-service login: admin-service
forwards it as `X-Admin-User-ID` with its service credential, and it is never typed into the request. gmb-service
and its database refuse an approval whose administrator id equals the requester's. See **Trust model** below for
what this does and does not prove.

**Evidence.** Exactly one method per request:

| `evidence_method` | Acceptable evidence |
|---|---|
| `owner_confirmed_google_ui` | The business owner, signed in to Google Business Profile, confirms what the field shows (§5, item 1). |
| `google_support_case` | A Google support case states whether the edit was applied or rejected. |
| `runbook_read_only_check` | The read-only check of §5, done by the requesting administrator. |

`evidence_ref` is an identifier only, such as a ticket or case number (letters, digits, `.`, `_`, `:` and `-`; at
most 64 characters). Never paste profile text, screenshots or links. `observed_at` is when the evidence was observed;
it must be after the write started and not in the future. `reason` is a lowercase code such as
`google_support_confirmed`.

**Procedure** (admin panel, or `POST /api/v1/admin/gmb/fixes/{fix_id}/resolution`):
1. Find the fix in the list: `GET /api/v1/admin/gmb/fix-resolutions?state=unresolved`. Each item shows its origin,
   gate, age, escalation state and any open request.
2. **Requester** collects the evidence and sends `{"action":"request","outcome":"applied"|"not_applied",
   "evidence_method":…,"evidence_ref":…,"observed_at":…,"reason":…}`. One open request per fix. An identical repeat
   is harmless; a different one is refused with `409 RESOLUTION_REQUEST_PENDING`.
3. **Approver** (a different administrator) checks the evidence independently and sends `{"action":"approve",
   "request_id":…,"outcome":…}`, restating the outcome. `409 SAME_ADMINISTRATOR` and `409
   RESOLUTION_OUTCOME_MISMATCH` mean nothing was recorded.
4. If the request is wrong, **any administrator holding `gmb.fix_resolutions.resolve`** — the requester
   withdrawing it, the intended approver, or a third one — sends `{"action":"reject","request_id":…,"reason":…}`.
   A rejection resolves nothing and releases nothing; a new request can then be made. A rejected request can't be
   approved.

**What each outcome does** (only once the approval has committed):
- **`not_applied`:** the W5 fix stops blocking and stops counting as possibly applied, but (owner decision M3) a
  **post-resolution gate** stays on that profile and field. A waiting fix is claimed by the worker on a later pass and
  reads Google itself, then:
  - shows a different value → `STALE google_value_changed`, nothing written;
  - shows its exact base value and `hasPendingEdits: true` → requeued for 6 h (event `checked_claim_pending_edits`),
    no attempt used, nothing written;
  - shows its exact base value but **no** `hasPendingEdits` field → requeued for 30 min (event
    `post_resolution_pending_unconfirmed`), no attempt used, nothing written: an absent flag is not enough here;
  - an unreadable or misidentified answer → requeued (event `checked_claim_ambiguous`), nothing written; a failed
    read is retried as usual;
  - shows its exact base value and `hasPendingEdits: false` **explicitly** → the ordinary execution goes on
    (validation, dry run, edit budget). The gate is recorded cleared — one `pending_gate_cleared` event on the
    resolved fix, timestamped at that read, whose `related_fix_id` is the waiting fix that made the read; the admin
    view then shows `pending_gate: "cleared"` — **only in the same commit as the write-start marker**, right before
    the real write. If anything stops the attempt before that
    (validation, dry run, budget, a lost claim, a failed commit), nothing is recorded: the gate stays open and the next
    attempt reads Google again and needs an explicit false again.
  - **The gate is reopened when that write proves not to be on Google** — exactly the clearings of that waiting
    fix (`pending_gate_cleared` events whose `related_fix_id` is that fix, minus the `pending_gate_reopened` events
    already attributed to it), never another waiting fix's and never an unattributed one. One
    `pending_gate_reopened` event per outstanding clearing is appended on the resolved fix, with the same
    `related_fix_id` (events are never edited or deleted), in the **same commit** as the waiting fix's requeue or
    failure — both are saved or neither is. It happens in two cases:
    - **R1, definitive refusal:** Google refused the write — a 429 (back to APPROVED, marker reset), a definitive
      4xx (400 / 403 / 404 / `invalid_grant`), the write call failing its own auth or preparation, or a **second
      received HTTP 401** after the one forced token refresh (FAILED `google_auth_failed`, as when the token was
      already refreshed earlier in the attempt). The 4xx / 401 terminal outcomes are unchanged.
    - **Proven no-write (`write_not_applied`):** after an ambiguous write the fix is UNKNOWN and is only ever
      read. A full 24 h after the write started, a fresh, well-formed read still showing exactly the original value
      with nothing pending ends it FAILED `write_not_applied` — and only then is the gate reopened.
  - **UNKNOWN is not "not applied".** While the waiting fix is UNKNOWN (5xx, timeout, failed read-back, lost lease)
    its write may still be on Google: the gate stays cleared, but the field stays **blocked** — every other fix of
    that profile and field, from any Sendlo account, waits behind the UNKNOWN write — and nothing is re-sent. A
    failed, malformed or ambiguous reconciliation read, a read showing pending edits (→ ACCEPTED_PENDING_GOOGLE), a
    different value, or the applied value never reopens the gate. Anything else after a refresh (a timeout, a
    transport error, a malformed answer, a refresh that fails in transit) stays ambiguous → UNKNOWN.
  - After a reopening, the admin view shows `pending_gate: "open"` again and the next write of that profile and
    field — the same fix's retry, a later proposal, or another account's fix of the same profile — needs a fresh
    read with `hasPendingEdits` **explicitly boolean false** again (true / absent / null / non-boolean / wrong
    profile / unreadable → requeued, nothing written). The gate counts as cleared while its `pending_gate_cleared`
    events outnumber its `pending_gate_reopened` events.
  - Gate events written before migration `a7e2c9d4b3f1` carry no `related_fix_id` and are never reopened
    automatically (no such events exist outside test databases: the gate code was never deployed).
  **Open question (P3.10):** Google's JSON may leave a false `hasPendingEdits` out altogether. If it does, this gate
  never clears by itself and the waiting fix expires with nothing sent — safe, but the field stays unwritable through
  Sendlo until that is settled.
- **`applied`:** the W5 fix stops blocking but keeps counting as applied. A waiting fix whose base was seen before
  the applied value was observed goes `STALE base_superseded` without a Google call; the owner makes a new proposal.
  A later proposal still makes its own fresh read and needs its exact base value. Nothing is created or executed
  automatically.
- Other, unrelated blockers stay in both cases (another unresolved W5 fix, an `UNKNOWN` or pending write, an
  `EXECUTING` fix).

**Missing or inconclusive evidence.** Do not resolve. The fix keeps blocking its field, which is the safe state, and
the waiting fix will eventually expire with nothing sent. Escalate to the GMB backend owner (§6) with the fix id and
what was tried. Never pick an outcome to "unblock" a field.

**Schema dependency (deployment order).** The gate attribution needs migration `a7e2c9d4b3f1`
(`gmb_audit_fix_events.related_fix_id`, nullable, after `d8a3f5c2e917`). Apply it **before** deploying the code that
uses it, with both fix flags off; earlier code ignores the column. Its downgrade is refused unless explicitly
authorised (it destroys the attribution); roll back the code instead.

**Write-once.** A resolution can't be changed or withdrawn through the API. In the database, ordinary SQL statements
are refused too: any update or delete of the history; any change to a fix's `manual_*` record once set, or a record
not backed by an approval; any fix inserted already resolved; any delete of a resolved fix, of one with history, or
of an unresolved W5 fix (also by deleting its location); any change to the columns or events that classify such a
fix. A wrong approved resolution is a defect to escalate, not something to edit.

**Trust model — what these protections do NOT cover** (deployment prerequisites, not implemented):
- **The database role.** Triggers stop ordinary SQL, not a role that can switch them off. Today production runs the
  stock Postgres image with `POSTGRES_USER=sendlo`, which makes `sendlo` a superuser and the owner of every table,
  and every service connects as it — so anyone holding that credential (any service, or anyone with a service's
  environment) can disable the triggers, set `session_replication_role = replica`, or drop the tables. Stronger
  enforcement needs a separate **non-superuser application role** (no table ownership, no trigger or DDL
  privilege), with migrations run by a separately controlled owner/migration role.
- **The administrator identities.** gmb-service does not authenticate administrators itself: it trusts the
  `X-Admin-User-ID` header of any request that carries `ADMIN_SERVICE_CREDENTIAL`, and that credential is currently
  the same in every service. So the two-person rule proves that two DIFFERENT administrator ids were recorded, not
  that they are two real, separately authenticated people. The internal route has no public nginx location and the
  gmb container has no host port, but another service holding the shared credential could still present any ids.
  Stronger options: a credential held **only by admin-service**, or an administrator identity assertion signed by
  admin-service and verified by gmb-service.
- Until both are in place, treat a recorded resolution as trustworthy only together with admin-service's own audit
  log (`gmb.fix_resolution.*` entries for the same fix, by the same administrators).

**Retention and key rotation.** Resolved and requested fixes, their history, and unresolved W5 fixes are never
deleted by the retention sweeps (and the database refuses it). `key_versions_in_use` lists **every**
resource-key secret version stored on any retained fix — exactly the set the worker requires before it claims
anything. Never retire a listed version: with one missing the worker claims nothing (`gmb_fix.claims_refused`). A
version not listed is carried by no fix at all. Rows are retained for 12 months of metadata, and protected rows
indefinitely (a legal/privacy decision is pending), so a version can stay required for a long time.

**When manual resolution isn't available** (admin-service down, no second administrator): nothing to do in an
emergency. The block holds and nothing is written. Don't bypass it in the database (§7): there is no supported
maintenance switch, and the only bypass is the privileged role described above.

## 4. Reading the outcome codes

| Code (event `code` / `failure_code`) | Meaning | Is the change possibly live on Google? |
|---|---|---|
| `ambiguous_write` (→ `UNKNOWN`) | The real write ended in a 5xx, timeout or transport error. Google may or may not have applied it. | **Possibly.** Wait for reconciliation. |
| `write_not_applied` (`FAILED`) | After the write, Google kept showing the **byte-identical original list** for 24 h of read-only checks. It also reopens any post-resolution gate this fix's write start cleared (§3.3). | Unlikely, but this is still an inference from reads. Check manually (§5) before telling the owner it didn't happen. |
| `google_auth_failed` (`FAILED`) | Google refused the access token: the refresh grant is dead, or the write got a received HTTP 401 again after the one forced refresh (no further retry). Definitive; it reopens any gate this fix's write start cleared (§3.3). The account needs reconnecting. | **No** — a 401 is an authorisation refusal. |
| `readback_mismatch` (`FAILED`) | After the write, Google showed neither the original nor exactly the expected list: re-ordered, de-duplicated, rewritten, or partly applied. Strict policy: never success. | **Yes, possibly partly or in an altered form.** Escalate (§6). |
| `outcome_unverifiable_content_expired` (`FAILED`, P3.7.1) | A write was sent, but the stored record needed to judge a read-back was cleared by retention before the outcome was confirmed. Google wasn't read. | **Unknown, possibly live.** Escalate (§6). |
| `outcome_unverifiable_approval_record_incomplete` / `outcome_unverifiable_approval_unreadable` (`FAILED`) | A write was sent, but the stored record no longer agrees with its durable hashes or can't be parsed. Should never happen; indicates tampering or corruption. | **Unknown, possibly live.** Escalate (§6) as a defect. |
| `base_superseded` (`STALE`, P3.7.2) | Another fix of the same location and field, approved against the same base, may already have changed it (§3.1). This fix sent nothing and read nothing. | **Not by this fix.** The other fix's own status says whether its change is live. |
| `resource_changed` / `location_identity_invalid` (`FAILED`, M2.4) | At claim or execution, the location no longer pointed to the Google profile the fix was proposed for, or its identity was invalid (§3.2). Google wasn't called. | **No, not by this fix.** |
| `checked_claim_pending_edits` / `checked_claim_ambiguous` (event on `APPROVED`, M2.4) | A checked claim after a W5 gate found pending edits, or an answer it couldn't judge (§3.2). Nothing was written and no attempt was used. | **No, not by this fix.** |
| `manual_resolution_requested` / `manual_resolution_applied` / `manual_resolution_not_applied` / `manual_resolution_request_rejected` (events, actor `ADMIN`, M2.5) | A step of the two-person resolution (§3.3); the fix's status never changes. | As recorded by the resolution. |
| `manual_resolution_required` (event on the W5 fix, M2.4) | That fix's possible write still can't be told apart from pending edits after its horizon (§3.2). Its status is unchanged. | **Unknown.** Escalate (§6). |
| `reconcile_crashed` (event only; status unchanged) | Reconciliation raised unexpectedly. The fix's next read was pushed back (5 min, doubling to at most 6 h); nothing was written. | Unchanged from before the crash. Repeated crashes of the same fix are a defect: escalate. |

The log events that go with these codes:

| Log event | Level | When |
|---|---|---|
| `gmb_fix.reconcile_crashed` | error (with traceback) | Reconciliation of one fix raised unexpectedly; the pass continues. |
| `gmb_fix.reconcile_deferred` | warning | Followed a crash: the fix's next read was pushed back by `delay_seconds`. |
| `gmb_fix.reconcile_defer_failed` | error | The backoff itself failed. Treat as urgent: likely a database problem. |
| `gmb_fix.readback_mismatch` | error | §4 `readback_mismatch`. |
| `gmb_fix.write_not_applied` | warning | §4 `write_not_applied`. |
| `gmb_fix.outcome_unverifiable` | warning | §4 `outcome_unverifiable_*` (`reason`, `from_status`). |
| `gmb_fix.services_scheduled` | info | Approved services fixes were made due (`count`). |
| `gmb_fix.base_superseded` | warning | §4 `base_superseded` (`fix_id`, `fix_kind`, `superseded_by`: the other fix's id). |
| `gmb_fix.claims_refused` | critical | M2.4: no claim this pass — invalid key configuration or a stored key version not loaded (`reason`). |
| `gmb_fix.claim_refused` | warning | M2.4: one fix ended `resource_changed` / `location_identity_invalid` / `LOCATION_CONTENT_EXPIRED` at claim (`code`). |
| `gmb_fix.checked_claim_pending_edits` / `gmb_fix.checked_claim_ambiguous` | warning | M2.4: a checked claim requeued (§3.2). |
| `gmb_fix.manual_resolution_required` | error | M2.4: `fix_id` (the W5 fix) needs an operator; `waiting_fix_id` is held by it. |
| `gmb_fix.manual_resolution_requested` / `gmb_fix.manual_resolution_recorded` / `gmb_fix.manual_resolution_request_rejected` | warning | M2.5: a resolution step (§3.3) for `fix_id` (`request_id`, `outcome`). |
| `gmb_fix.post_resolution_pending_unconfirmed` | warning | M3: after `not_applied`, a waiting fix's read had no `hasPendingEdits` field; requeued, nothing written (§3.3). |
| `gmb_fix.pending_gate_cleared` | info | M3: the post-resolution gate of `fix_id` was recorded cleared together with `waiting_fix_id`'s write-start marker, after a read at `observed_at` showed `hasPendingEdits: false` explicitly. |
| `gmb_fix.pending_gate_reopened` | warning | `waiting_fix_id`'s write proved not to be on Google, so its clearing of the post-resolution gate of `fix_id` is reopened (`reason`: `rate_limited`, `write_rejected`, `write_refused`, `write_unauthorized` (second 401), `fix_disabled` — R1; `write_not_applied` — reconciliation). |
| `gmb_fix.claim_lost_before_write` | warning | A worker found, right before its write, that it no longer owned the execution; it sent nothing (`status` is what it found). |
| `gmb_fix.executed` / `gmb_fix.item_processed` | info | One execution finished (`status`, `code`). |

## 5. Checking the real Google profile without writing

Rules: read only. **Never** send a `PATCH`. **Never** extract or use a stored OAuth token by hand. **Never**
use a "create proposal" or "approve" action to look at the profile.

1. **Business Profile UI.** In staging, use only the Sendlo-owned test profile, signed in as its owner. Open the
   profile's Services list and compare it with what the owner approved, on screen. Don't copy it out.
2. **Sendlo's read-only options route** (needs `GMB_SERVICES_FIX_ENABLED` on, in that environment, and the
   profile owner's session): `GET /api/v1/gmb/locations/{location_id}/services-fix/options`.
   - It reads Google and writes nothing. It creates no proposal and uses no AI quota.
   - Compare its `fingerprint` with the fix's `before_hash` (§3):
     - **equal**: Google still shows the exact list the proposal was made against, so the write is not visible;
     - **different**: the list changed, by this write or by someone else.

Google may show pending edits differently from the live profile. Record what you saw and when, against the fix
id.

## 6. Escalating a possibly-applied, unverified change

Applies to `UNKNOWN` lasting more than 24 h, `readback_mismatch`, any `outcome_unverifiable_*`, a
`write_not_applied` you couldn't confirm, and repeated `reconcile_crashed` for one fix.

1. Stop. Do not retry, re-approve, edit or reset anything (§7).
2. Collect the fix id, `fix_kind`, `status`, `failure_code`, `google_request_started_at`, the event history (§3),
   and the matching log lines. Collect no profile content.
3. Do the read-only check (§5) and note the result.
4. Escalate to the GMB backend owner with the above. They decide whether and how to tell the business owner.
   Sendlo never deletes, renames or re-orders services (P3 scope); any correction on Google is made by the
   business owner.
5. Known limitations (audit findings, all open):
   - **F2:** the admin account-deletion report counts services fixes under `description_fixes`; don't rely on that
     report for services fixes.
   - **F3:** `REVERTED_BY_GOOGLE` is used for any mismatch after a pending review (§3).
   - **F4:** a context failure during reconciliation (for example the account was disconnected) ends a plain
     `FAILED` with that code, although the write may be live; check `google_request_started_at` and the event
     history (an `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` step before `FAILED`) and treat it as possibly applied.

## 7. Never do manually

- Re-send a services write by any means: API explorer, script, `curl`, or a replayed request.
- Change a fix's `status`, `google_request_started_at`, `next_attempt_at`, `attempt_count` or `claim_token`. In
  particular, never move an `UNKNOWN`, `ACCEPTED_PENDING_GOOGLE`, `FAILED`, `STALE` or `REVERTED_BY_GOOGLE` fix
  back to `APPROVED`.
- Edit `before_value`, `before_hash`, `proposed_value`, `approved_value`, `approved_value_hash` or
  `consent_text_version`.
- Delete fix or event rows.
- Try to "unblock" a fix that waits behind another fix of its location (§3.1), for example by changing the other
  fix's status or the waiting fix's `before_hash`. The wait is what stops one write replacing another.
- Use the P2 description endpoints on a services fix. They refuse with `409 FIX_KIND_MISMATCH` anyway.
- Write, change or delete `manual_*` columns or `gmb_audit_fix_resolutions` rows, or disable their triggers. Use §3.3.

## 8. Staging log-watch checklist (manual)

There are no alerts. While both flags are on in staging, someone named in the staging plan watches the
`gmb-fix-worker` logs at least at the start, after each approval, and then daily. Filter by event name and look up
the fix id (§3).

| Watch for | Expected in a healthy run | Act when |
|---|---|---|
| `gmb_fix.services_scheduled` | Once per approval, `count` matching the approvals | An approval never appears, or appears with the wrong count. |
| `gmb_fix.executed` | One per scheduled fix | A fix never reaches it. |
| `gmb_fix.reconcile_crashed` | **None** | Any occurrence: escalate (§6) with the traceback. |
| `gmb_fix.reconcile_defer_failed` | **None** | Any occurrence: urgent, database or worker problem. |
| `gmb_fix.readback_mismatch` | None on the test profile | Any occurrence: manual check (§5), then escalate. It also tests the unverified assumption that Google echoes unchanged items exactly. |
| `gmb_fix.write_not_applied` | None | Any occurrence: manual check (§5). |
| `gmb_fix.outcome_unverifiable` | None (a staging run is shorter than the 30-day retention) | Any occurrence: escalate. |
| `gmb_fix.base_superseded` | Only when two proposals for one location were approved against the same list | Check `superseded_by` is a fix you can explain; the owner needs a new proposal. |
| `gmb_fix.claim_lost_before_write` | **None** | Any occurrence. The fix was no longer this worker's when it was about to write: its lease (`GMB_FIX_CLAIM_TTL_SECONDS`) expired while the worker was still working (the log's `status` is then `UNKNOWN`), its claim was replaced, or an account deletion cancelled it meanwhile (`status` `CANCELLED`). Nothing was sent in any case. Look up the fix's events (§3) and escalate with the fix id. |
| An `APPROVED` fix due for a long time | Only while another fix of the same location and field is `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` (§3.1) | No such other fix exists: escalate. |
| Worker heartbeat and pass cadence | Passes, then sleeps of `GMB_FIX_POLL_INTERVAL_SECONDS` when idle | Back-to-back passes with no progress. |

Daily read-only snapshot during staging: the first query in §3. Every services fix should be moving toward
`APPLIED` or a terminal state you can explain.

## 9. What this runbook does not authorise

Nothing here grants access to staging or production, permits a flag change, a deployment, a migration, a backfill,
or a live Google, Meta or Razorpay call or write. Those remain separately approved steps; for P3 they belong to the
P3.10 release gate.
