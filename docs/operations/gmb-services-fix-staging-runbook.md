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
| `APPROVED`, `next_attempt_at` set | Due or waiting to retry. | No (unless the `write_already_started` guard fires) | Claimed by the worker. |
| `EXECUTING` | Claimed by a worker (lease `GMB_FIX_CLAIM_TTL_SECONDS`). | Maybe, if `google_request_started_at` is set | Finishes, or the lease expires. If no write started: back to `APPROVED`, or `FAILED attempts_exhausted` once attempts run out. If a write started: `UNKNOWN`. |
| `UNKNOWN` | A write was sent and the outcome isn't known yet (`ambiguous_write`, `readback_failed`, `readback_unchanged`, `lease_expired`, `write_already_started`). | Yes | Read-only reconciliation: first read about a minute later, then every 1 h, then every 6 h. An unchanged list 24 h after the write started ends `FAILED write_not_applied`. Never resent. |
| `ACCEPTED_PENDING_GOOGLE` | Google accepted the write and reports pending edits. `hasPendingEdits` covers the whole location, so an unrelated pending edit also keeps it here. | Yes | Read again (1 h, 6 h, then daily) for up to 30 days: `APPLIED`, or `FAILED pending_review_timeout`, or `REVERTED_BY_GOOGLE`. |
| `STALE` | The services list on Google changed since the proposal (fingerprint mismatch). Nothing was overwritten. | No | The owner must make a new proposal. |
| `FAILED` | Terminal. **Read `failure_code`**: some codes mean nothing was sent, others mean the write may be live (§4). | Check `google_request_started_at` | None. Never retried automatically. |
| `APPLIED` | A read-back matched the expected list exactly, with no pending edits. | Yes | One re-audit is queued. |

## 4. Reading the outcome codes

| Code (event `code` / `failure_code`) | Meaning | Is the change possibly live on Google? |
|---|---|---|
| `ambiguous_write` (→ `UNKNOWN`) | The real write ended in a 5xx, timeout or transport error. Google may or may not have applied it. | **Possibly.** Wait for reconciliation. |
| `write_not_applied` (`FAILED`) | After the write, Google kept showing the **byte-identical original list** for 24 h of read-only checks. | Unlikely, but this is still an inference from reads. Check manually (§5) before telling the owner it didn't happen. |
| `readback_mismatch` (`FAILED`) | After the write, Google showed neither the original nor exactly the expected list: re-ordered, de-duplicated, rewritten, or partly applied. Strict policy: never success. | **Yes, possibly partly or in an altered form.** Escalate (§6). |
| `outcome_unverifiable_content_expired` (`FAILED`, P3.7.1) | A write was sent, but the stored record needed to judge a read-back was cleared by retention before the outcome was confirmed. Google wasn't read. | **Unknown, possibly live.** Escalate (§6). |
| `outcome_unverifiable_approval_record_incomplete` / `outcome_unverifiable_approval_unreadable` (`FAILED`) | A write was sent, but the stored record no longer agrees with its durable hashes or can't be parsed. Should never happen; indicates tampering or corruption. | **Unknown, possibly live.** Escalate (§6) as a defect. |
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
5. Known limitation: the admin account-deletion report counts services fixes under `description_fixes`. Audit
   finding F2 is open, so don't rely on that report for services fixes.

## 7. Never do manually

- Re-send a services write by any means: API explorer, script, `curl`, or a replayed request.
- Change a fix's `status`, `google_request_started_at`, `next_attempt_at`, `attempt_count` or `claim_token`. In
  particular, never move an `UNKNOWN`, `ACCEPTED_PENDING_GOOGLE`, `FAILED`, `STALE` or `REVERTED_BY_GOOGLE` fix
  back to `APPROVED`.
- Edit `before_value`, `before_hash`, `proposed_value`, `approved_value`, `approved_value_hash` or
  `consent_text_version`.
- Delete fix or event rows.
- Approve a second services proposal for the **same location** while another of its services fixes is `UNKNOWN`
  or `ACCEPTED_PENDING_GOOGLE`.
  - Services fixes are limited to one active fix per Action Center item, not per location.
  - It is not yet verified whether Google's read during a pending review shows the pending list. If it doesn't,
    a second write could replace the pending one or duplicate services.
- Use the P2 description endpoints on a services fix. They refuse with `409 FIX_KIND_MISMATCH` anyway.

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
| Worker heartbeat and pass cadence | Passes, then sleeps of `GMB_FIX_POLL_INTERVAL_SECONDS` when idle | Back-to-back passes with no progress. |

Daily read-only snapshot during staging: the first query in §3. Every services fix should be moving toward
`APPLIED` or a terminal state you can explain.

## 9. What this runbook does not authorise

Nothing here grants access to staging or production, permits a flag change, a deployment, a migration, a backfill,
or a live Google, Meta or Razorpay call or write. Those remain separately approved steps; for P3 they belong to the
P3.10 release gate.
