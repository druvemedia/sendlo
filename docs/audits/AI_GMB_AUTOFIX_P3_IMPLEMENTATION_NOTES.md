# GMB Auto-Fix P3 (services): implementation notes

Status: **in development** on `feature/gmb-autofix-p3-services`, not released. `GMB_SERVICES_FIX_ENABLED`
defaults to `false`. No live Google write has been made. Each phase needs explicit approval before it starts.
The P3.10 release gate (deploy, live run on a Sendlo-owned test profile, flag on) is separately gated.

## Approved decisions (2026-11-25)

1. **Editing scope.**
   - Add services only, and fill only missing descriptions.
   - Never delete, rename, reprice, reorder or overwrite an existing description.
   - Every existing service is preserved, including fields Sendlo doesn't understand.
   - Duplicate and over-stuffed services (SVC_006, SVC_007) stay manual guidance.
2. **Custom services.**
   - Names come only from the owner, entered in Sendlo.
   - The owner selects the category. The primary category is only a preselected suggestion, which the owner must
     confirm.
   - AI may write descriptions, never names.
3. **Quota.** One services proposal uses one unit of the monthly 20-proposal AI quota, however many descriptions it
   contains. At most 10 new services per fix, enforced server-side.
4. **Flag.** `GMB_SERVICES_FIX_ENABLED=false`. P2 is unchanged. P3 routes and workers fail closed when the flag is
   off or unavailable. *Refined for P3.6 (decision E): execution needs both this flag and `GMB_FIX_ENABLED`; see
   below.*
5. **Consent.** P3 has its own consent version, which:
   - explains that Google may replace the whole services list on a write;
   - explains that Sendlo preserves existing services and adds only owner-approved additions;
   - requires explicit approval.

   P2 consent never authorises P3.
6. **Test profile.** No live writes and no deploy. The requirements for an eligible Sendlo-owned test profile
   belong to P3.10.

## Phase status

| Phase | Content | State |
|---|---|---|
| P3.0 | Per-kind fix interface (`app/services/fix/kinds.py`); only DESCRIPTION is registered | Done (commit `f1534d7`) |
| P3.1 | Services read and write on the Google client; `service_items.read_state` (editability, verbatim items) | Done (commit `f1534d7`) |
| P3.2 | Read-modify-write merge, full-list fingerprint, pre-write check (`app/services/fix/service_merge.py`) | Done (commit `e5e2d2e`); not wired into the worker |
| P3.3 | Content validator (`app/services/fix/service_validation.py`) | Done (commit `da43326`) |
| P3.4 | Proposals and AI descriptions (`app/services/fix/service_proposals.py`) | Done (commit `7256323`) |
| P3.5 | API and owner approval (`app/api/v1/service_fixes.py`, `app/schemas/service_fix.py`) | Done (commit `219d105`) |
| P3.6 | Execution and worker integration (`service_kind.py`, `registry.py`, executor hooks, scheduler) | Done (commit `e71b8ae`); flags off, no live execution |
| P3.7.1 | Audit F1: reconciliation crash safety; [staging runbook](../operations/gmb-services-fix-staging-runbook.md) | Done (commit `1d209de`); flags off |
| P3.7.2 | Per-location write concurrency, both kinds (same-field blocking, superseded base, pre-write claim check) | Implemented, uncommitted; flags off |
| P3.7.4 | Audit M1: descriptions no longer requeue/re-send after an unchanged read-back (decision B for both kinds) | Implemented, uncommitted; flags off |
| P3.7 – P3.10 | Deletion reporting (F2), web, docs, release gate | Not started |

## The P3.5 API contract

All three routes need `GMB_SERVICES_FIX_ENABLED` (409 `SERVICES_FIX_DISABLED`; `GMB_FIX_ENABLED` never enables
them). They refuse a restricted account (H1: 403 `ACCOUNT_RESTRICTED`, 503 while state is unknown) and are
registered as gated in the H1 route inventory. A foreign id is a 404. They read Google and never write to it.

**`GET /gmb/locations/{location_id}/services-fix/options`** returns what the owner chooses against:
- `fingerprint`: the full-list fingerprint of Google's current services.
- `services`: rows with position, kind, name, category, description and `has_price`. Never a raw Google item, and
  never a price.
- `categories`: the location's categories, with the primary flagged.
- `catalogue`: the eligible catalogue services (`already_on_profile` per entry), or `null` when Google's catalogue
  couldn't be read. Catalogue choices are then refused.
- `catalogue_complete` and `limits`.

**`POST /gmb/actions/{action_id}/services-fixes`**, with `Idempotency-Key`, returns 201, or 200 on a replay, with
`{fix, quota, created}`:
- The body is `{base_fingerprint, catalogue[], custom[], fills[]}`.
- Each description is `{mode: OWNER|AI|NONE, text?}`. Text is required exactly for OWNER, and fills can't be NONE.
- Owner text is NFC-normalised and trimmed, never truncated. Over-long text is refused with the validator's codes.
- Behaviour is P3.4's `propose`.

**`POST /gmb/fixes/{fix_id}/approve-services`** takes `{expected_version, approved_fingerprint, proposal_hash,
consent: true}`:
- `approved_fingerprint` is the fix's `services.base_fingerprint`; `proposal_hash` is its `services.proposal_hash`,
  the SHA-256 of the stored payload.
- On success the fix is APPROVED with `lifecycle: approved_not_sent`, `execution.scheduled: false`, and the message
  "Approved. Nothing has been sent to Google yet."

**Existing routes:**
- `GET /gmb/fixes/{id}` and `GET /gmb/locations/{id}/fixes` are kind-aware. A `SERVICE_ITEMS` fix has `values: null`
  and `proposed_value_hash: null`, a structured `services` block, `lifecycle`, `limits`, and the services `consent`
  text while approvable. Description fixes keep exactly their P2 shape.
- `POST /gmb/fixes/{id}/reject` and `/cancel` work for both kinds, so an owner can always stop a services fix.
- The description-only routes (`PUT`, `/approve`, `/regenerate`, `/retry`) refuse a services fix with 409
  `FIX_KIND_MISMATCH`. Without this guard a services proposal could be overwritten as description text.
- `/approve-services` likewise refuses a description fix.

**Lifecycle values:** `pending_approval`, `expired`, `generating`, `approved_not_sent`, `sending`,
`outcome_unknown`, `pending_google_review`, `applied`, `stale`, `failed`, `rejected`, `cancelled`, `superseded`,
`reverted_by_google`. Approval never reports execution or Google success: `in_progress` is false for an approved
services fix.

## P3.5 security decisions

- **Exact binding.** Approval needs consent `true` and all three bindings: the version (409 `VERSION_CONFLICT`),
  the stored list fingerprint (409 `FINGERPRINT_MISMATCH`) and the exact stored proposal (409 `VALUE_CHANGED`).
- **Atomic.** The owner's row is locked (`SELECT … FOR UPDATE` through the owner-scoped query) for the whole
  decision. Of concurrent approvals the second waits, then sees the fix is no longer PROPOSED. Three concurrent
  approvals produce exactly one APPROVED transition; a replay is refused.
- **Re-checked at approval:**
  - status PROPOSED (409 `INVALID_STATUS_TRANSITION` for any other status);
  - expiry (409 `PROPOSAL_EXPIRED`);
  - location eligibility, the restriction gate and an active paid plan, as P2 approval does;
  - a fresh Google read. Not editable or unknown → 409, nothing changes. A changed list moves the fix to STALE
    (409 `SERVICES_CHANGED`) and a new proposal is needed.
  - P3.3 validation of the stored change against fresh facts, plus a dry merge (422, nothing changes).
- **Consent only.** Approval stores `approved_value` (= the proposal), `approved_value_hash` (SHA-256 of it; P3.6's
  kind must hash the same way) and consent version `fix-services-consent-1`. P2 consent never satisfies it.
  `next_attempt_at` stays NULL, so no worker can claim the fix: the P2 worker claims only APPROVED fixes whose
  `next_attempt_at` is due. Approval calls no Google write, no executor and no worker. **P3.6 must schedule
  approved services fixes explicitly.**

## The P3.4 proposals (what P3.5 – P3.6 build on)

`GmbServicesFixService.propose(user_id, action_id, selection)` creates a `SERVICE_ITEMS` fix row. It composes the
P2 fix service and reuses its ownership, eligibility, restriction, Google profile read and quota reservation
unchanged.

**What it does:**
- Reads Google only: the services list, the profile and the categories catalogue.
- Writes nothing to Google, and nothing executes the row:
  - approval is P3.5;
  - the kind is unregistered with the executor until P3.6;
  - the P2 worker claims only APPROVED fixes.

**The owner's selection:**
- catalogue services the owner picked;
- services the owner named, each with a category the owner explicitly confirmed;
- descriptions to fill, by list position.

Each description is the owner's own text, `Describe.AI`, or none (fills always need one). The selection carries
the full-list fingerprint of the Google list the owner was looking at. If Google's list differs, the request is
refused with `SERVICES_CHANGED`; the owner's choices are never rebased silently.

**Validation before any quota unit:**
- the flag (`GMB_SERVICES_FIX_ENABLED` must be exactly true);
- the 10-addition cap;
- category confirmation;
- that the action is a services check (REL_006, SVC_001–004, SVC_008, SVC_009);
- restriction and paid plan (AI only);
- editability, the fingerprint, eligibility (unknown means refused);
- every owner text through P3.3, and a dry merge.

A request refused at any of these points takes no unit and creates no row.

**Quota:**
- A proposal that asks for any AI description takes exactly one unit of the shared monthly AI quota. It's
  reserved under the location row lock, in the same transaction as the row, before the provider is called.
- This is the P2 policy: once the provider has been called, the unit stays spent even if generation fails.
- Owner-written proposals take none.

**AI descriptions:**
- The AI receives only Google and owner facts and the owner's items (key, name, limit), and returns descriptions
  keyed to those items. Nothing else is read from its answer, so it can never name a service.
- Items that fail P3.3 are retried once (at most `MAX_AI_ATTEMPTS = 2` runs, each bounded by the provider chain),
  then fall back to a deterministic template ("{service} from {business} in {locality}."). The template is
  validated too.
- An addition left without a valid description is still proposed, without one, and listed in `undescribed`.
- A fill left without one is listed in `unfilled`, never silently dropped.
- The final change is validated whole, and dry-merged, before the row becomes PROPOSED. Otherwise the row is
  FAILED (`validation_failed`, `merge_rejected`, `nothing_to_propose`).

**Stored on the row:**
- `before_value`: Google's list exactly as read.
- `before_hash`: its full-list fingerprint.
- `proposed_value`: the change, plus per-item description sources, `unfilled` and `undescribed`. It round-trips
  via `payload_to_change`.

The text values are cleared by the existing 30-day content-retention sweep, like P2's.

**For P3.5:** the P2 fix API serializer (`app/schemas/audit_fix.py`) presents `before_value` / `proposed_value` as
description text. It must render `SERVICE_ITEMS` rows by kind before any services row can reach an owner.

## The P3.3 validator (what P3.4 – P3.6 must call)

`validate_services_change(change, facts)` is pure. It's separate from the merge (it imports only the change
types) and never touches the Google client. It returns every issue as `code`/`target`/`field`, with a message
per code, and never truncates or rewrites text.

**When to call it.** Run it on the proposal (P3.4), on owner edits and at approval (P3.5), and again immediately
before the write against fresh facts (P3.6).

**`ServicesFacts` inputs:**
- the location's categories;
- the per-category catalogue eligibility from `catalogue_from_categories` on a `categories.batchGet` (view=FULL)
  answer;
- the names the owner entered in Sendlo;
- the current list (`existing_services`);
- Google's places (`known_places_from`);
- the P2 grounding facts.

**Rules:**
- Custom names: only owner-entered, ≤ 140 characters, no places, no emoji or hidden characters.
- Descriptions: structured ≤ 300 characters, custom ≤ 250. Numbers, credentials and places must come from owner or
  Google facts. Never prices, links, contact requests, promotions or guarantees.
- Catalogue services: must be listed for one of the location's own categories. An unreadable catalogue fails
  closed (`category_eligibility_unknown`).
- At most 10 additions.

**Known limits, measured by probing:**
- *False negatives (not caught):*
  - spaced-out letters ("b e s t");
  - spelled-out phone numbers;
  - place names written in lower case, or introduced by words other than in / near / around / across / serving /
    throughout / covering / within;
  - promotional wording not on the lists.

  There's no gazetteer and no dictionary model. Owner approval, and Google's own review, remain the final checks.
- *False positives (rejected although fine):*
  - a capitalised common noun after "in" ("taps in Kitchens"), and names such as "Painting in Oil";
  - "experienced", "expert" and similar claims unless the owner's details already say so. This is deliberate,
    because AI-written text must not assert credentials.

## The P3.2 contract P3.6 must wire into the worker

The SERVICE_ITEMS kind (registered in P3.6) builds its write body only through
`service_merge.read_and_prepare` / `prepare_write`. That means:
- a fresh read immediately before writing;
- the fingerprint the owner approved;
- the approved `ServicesChange`.

Each `WriteRefused` maps onto the existing fix status machine like this:

| Refusal | Meaning | Fix outcome (P3.6) | Execution attempt |
|---|---|---|---|
| `UNREADABLE` | Google's answer can't be interpreted | Requeue, nothing written | Not consumed |
| `EDITABILITY_UNKNOWN` | `canModifyServiceList` isn't reported as `true` | Requeue, nothing written | Not consumed |
| `NOT_EDITABLE` | Google says this listing's services can't be changed | `FAILED service_list_not_editable` | Final |
| `LIST_CHANGED` | The list no longer matches the approved fingerprint | `STALE`, a fresh proposal is required (the stale approval is never merged) | Final |
| `MERGE_REJECTED` | The approved change can't be applied cleanly | `FAILED services_merge_rejected` | Final |

The dry run (`validateOnly`) and the real write both send `PreparedWrite.items` unchanged.
`PreparedWrite.after_fingerprint` is what the P3.6 read-back compares against. Google documents that it
de-duplicates services itself, which is why the merge rejects duplicate additions.

## The P3.6 execution (decisions A1–E, 2026-11-25)

**Architecture.** The existing fix worker and executor run services fixes through the P3.0 kind interface, and
nothing else was added to the worker loop:
- `app/services/fix/service_kind.py` holds `ServiceItemsFixKind`;
- `app/services/fix/registry.py` adds it to the registry the executor uses.

The executor gained only generic, optional kind hooks. Absent hooks mean the P2 behaviour, so description fixes
run exactly as before:
- a required consent version;
- `rewrite_if_unchanged`, `unchanged_window` and `mismatch_fails`;
- kind-raised `FixFail` / `FixRequeue`;
- extra `redis`, `read`, `google` and `location_resource` arguments for `validate`;
- a `prepared` result handed to `write`.

**Flags (decision E).**
- Proposals, options and approval need `GMB_SERVICES_FIX_ENABLED` only.
- Scheduling, claiming, execution and reconciliation of SERVICE_ITEMS need **both** flags. The worker's early
  return when `GMB_FIX_ENABLED` is off covers it, and the executor itself refuses too: its services kind is
  disabled, and claims, reconciliation and the scheduler filter by enabled kinds.
- Description fixes need `GMB_FIX_ENABLED` only, as before.
- A disabled kind is never claimed, so it never takes description claim capacity. This supersedes the "independent
  in both directions" wording of decision 4 above, and resolves the previously noted worker issue.

**Scheduling (A1).** Each pass, `FixExecutor.schedule_services` makes due the approved services fixes that meet
all of these:
- status APPROVED, never scheduled (`next_attempt_at` NULL);
- `approved_by` = the owner;
- services consent `fix-services-consent-1`;
- an approved value and hash;
- inside the content window;
- no write ever started.

It runs only when the kind is enabled, locks rows and skips others' locks, sets `next_attempt_at` and records a
`services_scheduled` event. That's all: it makes no Google call and executes nothing. Running it again schedules
nothing new. Approval itself still schedules nothing.

**State transitions.**
- APPROVED → EXECUTING: the claim takes the shared one-EXECUTING-fix-per-location index (covering both kinds),
  skips locked rows, and adds one attempt. Since P3.7.2 it also applies the per-location guard described below.
- Before any write, a fresh services read is fingerprint-checked against the approved list. Then:
  - a changed list → **STALE**;
  - not editable → **FAILED** `service_list_not_editable`;
  - unreadable or editability unknown → requeued, no attempt used;
  - a confirmed inactive plan → **FAILED** `plan_required`;
  - an unreadable entitlement → requeued, no attempt used;
  - fresh P3.3 re-validation fails → **FAILED** `validation_failed`;
  - the merge is rejected, including more than 10 additions → **FAILED** `services_merge_rejected`;
  - the wrong consent version or a tampered value → **FAILED** `consent_invalid`.
- Dry run (`validateOnly`) definitively rejected → **FAILED** `google_rejected`; nothing written.
- `google_request_started_at` is committed, then the real write (the same `PreparedWrite.items` as the dry run):
  - definitive rejection → **FAILED**;
  - 429 → requeued, `google_request_started_at` cleared (nothing applied);
  - 5xx or timeout → **UNKNOWN** `ambiguous_write`.
- Read-back:
  - exactly the expected list, no pending edits → **APPLIED**;
  - pending edits → ACCEPTED_PENDING_GOOGLE;
  - exactly the original list → **UNKNOWN** `readback_unchanged`;
  - anything else → **FAILED** `readback_mismatch`;
  - the read-back itself failed → UNKNOWN `readback_failed`.

**One potentially-applied write per approval (B).**
- The services kind sets `rewrite_if_unchanged = False`. UNKNOWN fixes are only ever reconciled by reading.
- An unchanged read-back stays UNKNOWN, backing off 1 h then 6 h, until 24 h after the write started. Then it is
  **FAILED** `write_not_applied`.
- If an approved services fix is ever claimed with `google_request_started_at` already set, the executor never
  writes; it moves it to UNKNOWN (`write_already_started`).
- A lease that died after the write started is swept to UNKNOWN, as in P2.
- Retries happen only where nothing can have been applied: before the write, or after a 429.

**Read-back policy (C, `service_merge.verify_readback`).** STRICT:
- VERIFIED only if the read-back's full-list fingerprint equals that of the expected list. The expected list is the
  original items exactly (order, prices, descriptions, unknown fields) with the approved fills and the approved
  additions appended, rebuilt by `merge`.
- UNCHANGED only if it is byte-equivalent to the original.
- **No normalisation tolerance.** If Google re-orders, rewrites, adds or drops anything — including its documented
  automatic removal of duplicated service items — the outcome is MISMATCH and the fix fails. False failures are
  accepted; false success never happens.

**Paid plan (D).** Re-checked immediately before writing, unlike P2, where approval authorises execution.

**No migration.** Existing statuses and columns cover all of this: `next_attempt_at`, `google_request_started_at`,
the before and approved values with their hashes, and the per-location index.

## P3.7.1: reconciliation crash safety (audit finding F1)

**Root cause.** The strict read-back rebuilds the expected list from the stored original list and approved change.
Those are Content, and the retention sweep clears them 30 days after the proposal, whatever the status. A services
fix still `ACCEPTED_PENDING_GOOGLE` at that point, or `UNKNOWN` while the kill switch was off, then made
`ServiceItemsFixKind.match` raise `FixFail("content_expired")`. `reconcile` called `match` outside its error
handling, so:
- the pass's transaction rolled back and the fix stayed due;
- the worker counted it as work and never slept, reading Google again on every pass;
- because it always sorted first, a batch of such fixes blocked reconciliation for both kinds.

The same `FixFail` arriving right after a real write would have reached the execute handler and ended `EXPIRED`,
which wrongly reads as "never sent".

**Fix (no migration, no API change, flags unchanged):**
- **Optional kind hook `unverifiable(fix)`.** `ServiceItemsFixKind` returns a reason when its record can no longer
  judge a read-back:
  - `content_expired`: the Content is cleared or missing;
  - `approval_record_incomplete`: a hash is missing, or the stored values no longer match `before_hash` /
    `approved_value_hash`;
  - `approval_unreadable`: the stored values can't be parsed.

  `reconcile` checks the hook before any Google call. If it returns a reason, the fix ends **`FAILED
  outcome_unverifiable_<reason>`** with `failure_retryable=false`, `google_request_started_at` kept (the API keeps
  `sent_to_google: true`) and the UNKNOWN / pending history kept in the events. It is never reported as "not
  applied" (`write_not_applied`, `EXPIRED`) and never as success. DESCRIPTION has no hook: P2 compares durable
  hashes and is unaffected.
- **Every read-back judged after a potentially-applied write** goes through `_judge_after_write`: execution's
  read-back, UNKNOWN reconciliation and pending re-checks. A `FixFail` from `match` there becomes the same
  unverifiable outcome.
- **Worker crash safety, generic.** A reconciliation that raises unexpectedly is logged
  (`gmb_fix.reconcile_crashed`), then deferred in a fresh transaction by
  `FixExecutor.defer_crashed_reconciliation`:
  - next read after 5 min, doubling per earlier crash of that fix, capped at 6 h;
  - a `reconcile_crashed` event is recorded;
  - status, Content and the write marker are untouched;
  - no Google call.

  `run_once` counts a crashed item as work only once it has been deferred, so the loop sleeps instead of spinning
  and later fixes of either kind get their turn.
- **Log events.** `gmb_fix.write_not_applied` and `gmb_fix.outcome_unverifiable` were added for the staging
  log-watch.

Tests: `tests/test_gmb_fix_reconcile_safety.py`. Operations:
[staging runbook](../operations/gmb-services-fix-staging-runbook.md).

**Not addressed here (audit, open):**
- F2: the deletion report counts services fixes as description fixes and omits `readback_mismatch`.
- F3: a pending-state mismatch is labelled `REVERTED_BY_GOOGLE`.
- F4: a context failure during reconciliation ends plain `FAILED`.
- The per-location concurrency gap observed here was investigated and fixed in P3.7.2 (next section).

## P3.7.2: per-location write concurrency (both kinds)

**What already held.** The Google write itself was one per location: the partial unique index
`uq_gmb_audit_fixes_executing_location` (`gmb_location_id WHERE status = 'EXECUTING'`, migration `f7c2a9d4e1b6`) is
enforced atomically by Postgres for both kinds, and `claim_due` skips a fix whose claim violates it. The active-fix
index `uq_gmb_audit_fixes_active_action` is per Action Center item, and up to 7 services checks and 7 description
checks can each have a fix on one location.

**The gap.** The slot was released as soon as a fix left `EXECUTING`, including into `UNKNOWN` (its write may still
land) and `ACCEPTED_PENDING_GOOGLE` (Google is reviewing it and, as `_apply_observation` already allows, may keep
showing the old value). Both kinds replace a whole field (`serviceItems`, `profile.description`), so:

1. fixes A and B for one location and field are approved against the same value V;
2. A is written and ends `ACCEPTED_PENDING_GOOGLE` (or `UNKNOWN`); the `EXECUTING` slot is free;
3. next pass, B is claimed, reads V (a `BEFORE` match: `_execute` doesn't consider `pending`), and writes "V + B",
   replacing A's submission (or being replaced by A's delayed one). Both could report success while one owner-approved
   change is lost.

The two fields are independent: a services write never touches the description, and the reverse.

**The guard (no migration; `FixExecutor.claim_due`).**
- Any `EXECUTING` fix blocks every other claim at its location (as before).
- An `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` fix blocks claims of fixes with the **same `update_mask`** at its location.
- **Superseded base.** A candidate is moved to `STALE` with code `base_superseded` (event actor SYSTEM; log
  `gmb_fix.base_superseded` with `superseded_by`) and **no Google read or write** when another fix at the same
  location with the same `update_mask` and the same non-null `before_hash` may have its write on Google:
  `google_request_started_at` set and status `EXECUTING`, `UNKNOWN`, `ACCEPTED_PENDING_GOOGLE` or `APPLIED`, or
  `FAILED` with `readback_mismatch` / `pending_review_timeout` / `outcome_unverifiable_*`, or `FAILED` after having
  been `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` (from the event log; this covers F4-style context failures). Never
  `write_not_applied` or `attempts_exhausted`, and never a definitive rejection of the write itself (`FAILED`
  straight from `EXECUTING`), `REVERTED_BY_GOOGLE` or `STALE`. The other fix must also not have finished before the
  candidate last saw its base, so a base seen again later (the field went back to it) stays valid. That time is the
  approval for services (`base_verified_at_approval`: approval re-reads Google and checks the fingerprint) and the
  proposal for descriptions (P2 approval doesn't re-read).
- **Order (P3.7.2.1): blockers first, then supersession.** A candidate blocked by an `EXECUTING` fix or by a
  same-field `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` fix waits, `APPROVED` and due, and is never made `STALE` on that
  account. Only once nothing blocks it is supersession checked. So an unresolved earlier write that later proves
  `write_not_applied` lets the candidate proceed; one that proves applied (`APPLIED`, or a `FAILED` outcome that may
  be on Google) makes it `STALE base_superseded` then. The supersession criteria are unchanged; with blockers first,
  their `EXECUTING` / `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE` branches can no longer decide a claim for the same field.
- **Atomicity.** The candidate query filters out blocked fixes (`NOT EXISTS`, so they take no batch slot and can't
  starve other locations or fields). For each candidate, inside its savepoint, the claim takes the location row with
  `SELECT … FOR NO KEY UPDATE SKIP LOCKED` (`GmbAuditFixRepository.try_lock_location_for_claim`), then re-runs the
  blocking check, then the supersession check, and only then moves the fix to `EXECUTING`. Claims of one location are serialised by that lock; under READ COMMITTED each
  re-check sees every claim committed before the lock was granted. `EXECUTING` is only entered here, and `UNKNOWN` /
  `ACCEPTED_PENDING_GOOGLE` only from the same row's `EXECUTING`, so no other path can create a blocker. The index
  stays as the backstop.
- **No waits, no deadlocks.** Fix rows and the location row are both taken with `SKIP LOCKED`: a busy location is
  "not now", tried next pass. `FOR NO KEY UPDATE` still conflicts with `lock_location` (P2 quota) and other claims,
  but not with inserts whose foreign key references the location.
- **Release.** The lock is a transaction-scoped row lock: the claim's commit or rollback, or a dropped connection,
  releases it. Nothing durable is held, so a crash leaks nothing. The logical "lock" is the fixes' own statuses: a
  lease that died after its write started is swept to `UNKNOWN` and keeps blocking its field; one that died before
  goes back to `APPROVED` and releases the location.
- **Reconciliation** is unchanged: read-only, lock-free, and it runs while another fix of the location executes.

**Pre-write claim check (`_execute`).** The commit of `google_request_started_at` releases the row lock until the
row is re-locked. Within that window, the lease sweep could move a fix whose lease had expired to `UNKNOWN`, and the
worker would still have written. Now, after the re-lock, the worker writes only if the fix is still `EXECUTING`
with its own claim token; otherwise it touches nothing and logs `gmb_fix.claim_lost_before_write` (the lease sweep
recovered it, its claim was replaced, or account deletion cancelled it). It also re-checks the kind's flag against
the settings the worker is running with. Those settings are read once per process (`get_settings()` is cached), so
changing a flag takes effect only after the worker restarts; a runtime toggle does not requeue work that is already
in flight. The check matters only for a settings object swapped in-process (tests): such a fix is requeued with the
marker reset, because nothing was sent.

**P2 effect.** A single description fix behaves as before (until P3.7.4, next section). With two or more description
fixes on one location, the next one now waits while an earlier one is unresolved, or goes `STALE base_superseded`
when its base was replaced, instead of overwriting it.

**No migration, no API change, no flag, consent or quota change.** `base_superseded` is a new value of the existing
free-form `failure_code`, on the existing `STALE` status.

Tests: `tests/test_gmb_fix_location_concurrency.py`.

**Still unverified (P3.10):** what Google's read returns during a pending review. The guard doesn't rely on it.

**A waiting fix can expire.** Its content window (≤ 30 days from its proposal) keeps running while it waits. Behind an
`ACCEPTED_PENDING_GOOGLE` fix it may wait up to the 30-day review window and end `EXPIRED content_expired` (no Google
call). Recovery is a new proposal by the owner once the blocker has finished; an AI proposal costs one unit, as any
proposal does. Waiting itself consumes nothing. See the staging runbook §3.1.

## P3.7.4: P2 ambiguous-write requeue race (audit finding M1)

**Root cause.** For descriptions, `rewrite_if_unchanged` was absent (the original P2 rule, True): after a write
whose read-back still showed the original text — an ambiguous write reconciled from `UNKNOWN`, or even a 200 whose
effect wasn't visible yet — `_apply_observation` called `_requeue`, which moved the fix back to `APPROVED` and
cleared `google_request_started_at`. That erased the only durable evidence that the write might still land:
1. description fix A's write times out; A goes `UNKNOWN`;
2. reconciliation reads the original text; A is requeued, its marker cleared; nothing blocks the field;
3. description fix B (same location, field and base) is claimed, reads the original text and writes;
4. A's request lands late and overwrites B. B reported `APPLIED`; A, re-claimed, reads its own text and reports
   `APPLIED` too, and in other orders A's text was sent a second time.

**Fix (one attribute pair, no migration, no API change).** `DescriptionFixKind` now sets
`rewrite_if_unchanged = False` and `unchanged_window = 24 h`, exactly as services (decision B). After a write, an
unchanged read-back keeps the fix `UNKNOWN` with its marker; it is only read (1 h, then 6 h backoff), becomes
`APPLIED` when its text appears, and `FAILED write_not_applied` once the original text is still there 24 h after the
write started. A description fix with the marker set is never written again (`write_already_started`).

**Why it is safe.** The evidence is the fix's own durable state — status `UNKNOWN` and `google_request_started_at`
— which no path clears while the write is unresolved (the marker is cleared only where nothing was sent: a 429,
the pre-write flag re-check, an owner retry of a pre-write `attempts_exhausted`). It
survives requeue (there is none), restarts and lease recovery (an `EXECUTING` fix with the marker is swept to
`UNKNOWN`). `UNKNOWN` blocks same-field claims (P3.7.2), so B waits; if A proves applied, B goes
`STALE base_superseded`; if A proves not applied after 24 h, B proceeds normally. `attempts_exhausted` can now only
follow pre-write retries or 429s, so its "not applied" classification in `_maybe_applied` is exact.

**P2 behaviour change (intended).** A description write whose read-back still shows the original text is no longer
re-sent automatically. Definitive rejections (`FAILED`, not retryable), 429s (requeued, marker cleared, retried),
pre-write requeues and owner retries of `attempts_exhausted` are unchanged. `write_not_applied` is not in
`RETRYABLE_FAILURES`, so after it the owner makes a new proposal (an owner decision could add it).

**Residual limit.** "Not applied" after 24 h is an inference from reads, as for services; a request Google applied
later still would not be detected. The 24 h bound is the same accepted policy as decision B.

Tests: `tests/test_gmb_fix_description_ambiguity.py` (race, non-application, delayed application, restart and
lease, scope, definitive outcomes, read failures, comparison failure, content expiry, cancellation and account
deletion, quota); `tests/test_gmb_fix_worker.py::test_unknown_with_the_original_value_stays_unknown_and_is_never_written_again`
replaces the test that asserted the old requeue-and-resend.

**Still open:** F2, F3 and F4 (P3.7.1 section) are unchanged by this phase.

## M2.4: cross-account claim coordination and W5 safety (both kinds)

The P3.7.2 rules now apply per Google **profile**, not per `gmb_locations` row. Operator view: runbook §3.2. Code:
`executor.py` module docstring and `claim_due`.

- **Matching** (`_same_profile`): the same location row, or a stored `resource_key` equal to the candidate's live
  resource under that fix's own version. Digests are computed for every accepted version (`candidate_keys`). Only
  keys, statuses, hashes and timestamps are compared: no proposal content, and no other row's Google resource. The
  batch pre-filter uses same row, or identical stored key and version; cross-version matches are found under the
  locks.
- **Locks and transaction boundary.** Per candidate, in one savepoint of the claim transaction:
  1. the fix row (`FOR UPDATE SKIP LOCKED`, from the batch select);
  2. the location row (`FOR NO KEY UPDATE SKIP LOCKED`, unchanged);
  3. the live identity read from that locked row;
  4. `pg_try_advisory_xact_lock(hashtextextended('gmb-fix-resource:' || canonical, 0))`;
  5. blockers, then supersession, then `EXECUTING`.

  Every lock is non-waiting, so no lock wait or deadlock is possible. Behaviour verified on PostgreSQL 16:
  - a rolled-back savepoint releases its advisory lock at once;
  - a released savepoint keeps it until the claim transaction commits, when the `EXECUTING` row becomes visible
    and takes over;
  - rollback and a dropped connection release everything.

  The lock is transaction-scoped only, so it is safe with the asyncpg pool. No pooler is deployed (none in any
  compose file).
- **Fail closed.**
  - No claims at all without a valid keyring that loads every version stored on any fix (`_claim_keyring`).
    This is deliberately conservative: retiring a version needs every row keyed with it gone, which is a 12-month
    metadata expiry or a future retirement procedure.
  - At claim, a candidate with no live identity, an invalid one, or a mismatched stored key ends `FAILED`
    (`LOCATION_CONTENT_EXPIRED` / `location_identity_invalid` / `resource_changed`) without a Google call. The same
    identity check runs again in `_execute`, before the token or any Google call.
- **W5** (`_unreadable_unresolved`): the write marker is set, and one of:
  - `FAILED outcome_unverifiable_*`;
  - `FAILED pending_review_timeout`;
  - `FAILED` reached from `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE`, except `write_not_applied`, `attempts_exhausted`
    and `readback_mismatch`;
  - `CANCELLED` reached from `EXECUTING` / `UNKNOWN` / `ACCEPTED_PENDING_GOOGLE`.

  Origin is "pending" when a deadline is recorded or the event log shows `ACCEPTED_PENDING_GOOGLE`. Gates:
  - unknown-origin: marker + 24 h;
  - pending-origin: the recorded `pending_recheck_until`. With none recorded there is no gate.

  Before its gate, a W5 fix is a same-field blocker. W5 always counts as "may be applied" (`CANCELLED` was added to
  `_maybe_applied`).
- **Checked claim** (`_check_unresolved_writes`, after the candidate's own read showed its base): with an open-gate
  W5 fix on the profile and field, the read must name this profile and carry a `metadata` object whose
  `hasPendingEdits` is absent or boolean false.
  - Pending edits: requeue for 6 h, no attempt used. Past the horizon (unknown-origin marker + 30 d; pending-origin
    its deadline), also `manual_resolution_required`.
  - Anything else: `checked_claim_ambiguous`, requeue for 30 min.

  The pending check applies only here (decision 4 unchanged).
- **Behaviour change (intended).** A W5 fix on the same location used to make a same-base waiting fix `STALE` at
  once. It now first blocks until its gate. The P3.7.2 and P3.7.4 tests asserting the old order were updated.
- **Not consumed: manual-resolution records.** They need write-once enforcement, which is M2.5. A complete,
  constraint-valid record releases nothing (tested).
- **Known limit: legacy fixes.** A legacy (NULL-key) fix on another row of the same profile isn't matched. Matching
  it would need that row's Google resource, which coordination must not read. Such fixes exist only in test
  databases.

## M2.5: two-person manual resolution, write-once audit, W5 retention

Operator procedure: runbook §3.3.

**Code:**
- gmb-service: `app/services/fix/resolution.py`, `app/api/v1/internal_fix_resolutions.py`, migration
  `d8a3f5c2e917`; gate attribution migration `a7e2c9d4b3f1` (M3 follow-up, below);
- admin-service: `app/api/v1/gmb_fix_resolutions.py`, migration `c9e2f4a7d815`.

- **Design: append-only history table plus write-once triggers.** I chose both, because a trigger on the M2.2
  columns alone can't hold the two-person workflow. Approval is a second, separately authenticated request, so the
  request step must be stored somewhere, and the evidence method has no M2.2 column. The parts:
  - `gmb_audit_fix_resolutions` holds every step: requested, approved, rejected.
  - The M2.2 `manual_*` columns keep their meaning. They are the fix's summary of its one approval, equal to it
    field by field.
  - Database triggers make the history append-only (UPDATE, DELETE and TRUNCATE are refused).
  - They require a different approver and the same outcome, and allow one open request and one approval per fix.
  - The summary can be set only to an approved row's values, and is immutable after that.
  - A deferred constraint trigger fails the commit if an approval lacks its summary.
  - A resolved fix, or one with any history, can't be deleted. The FK is `ON DELETE RESTRICT`, so a cascade from
    its location is refused too.
  - No fix can be INSERTed already resolved (remediation L1).
  - A protected fix — unresolved W5 (`gmb_fix_is_unresolved_w5`, the SQL twin of `_unreadable_unresolved`, pinned
    by a parity test), resolved, or with history — can't be deleted (also by a location cascade), its classifying
    columns can't change and its events can't be changed or deleted; the event log can't be truncated
    (remediation L2).
  - **Scope (remediation M1):** these triggers stop ordinary SQL under the intended application permissions. They
    do not stop a superuser or a sufficiently privileged table owner, and TODAY the application role is one: the
    stock Postgres image with `POSTGRES_USER=sendlo` makes `sendlo` a superuser and owner, and every service uses
    it. A separate non-superuser application role, with migrations by a separately controlled owner role, is a
    deployment prerequisite — not implemented.
  - **Identities (remediation M2):** the database proves two DIFFERENT administrator ids, not two real people.
    gmb-service trusts `X-Admin-User-ID` on any request with `ADMIN_SERVICE_CREDENTIAL`, which every service holds.
    A credential held only by admin-service, or a signed administrator assertion verified by gmb-service, is a
    deployment prerequisite — not implemented.
- **Authorization.** This reuses the established pattern: admin-service RBAC decides who may act, and the
  owning service trusts its credential plus the forwarded `X-Admin-User-ID` (not independently authenticated by
  gmb-service — see "Identities" above). The new permission codes are
  `gmb.fix_resolutions.read` and `.resolve`, granted to zero roles, so only SUPER_ADMIN holds them by default.
  Identities are never read from a body: unknown fields are refused.
- **Semantics.**
  - Once resolved, a fix is no longer W5 (`_unreadable_unresolved`), so it neither blocks nor triggers a checked
    claim.
  - `not_applied` also leaves `_maybe_applied`, so it never supersedes.
  - `applied` stays "may be applied". It also supersedes a waiting fix whose base was seen before
    `manual_observed_at`.
  - The resolution claims and executes nothing. The waiting fix is claimed later by the worker, and its own fresh
    read and base check still apply.
  - **M3 (owner decision, remediation):** after `not_applied`, a post-resolution gate keeps the pending-edits check
    for that profile and field until a fresh read shows `hasPendingEdits` EXPLICITLY false (absent = unconfirmed,
    requeued; true = requeued; no attempt used either way). **N1 (M2.6 finding, fixed):** the confirmation is
    recorded (`pending_gate_cleared` event on the resolved fix, timestamped at the read) only by `_start_write`, in
    the same commit as the write-start marker, after validation, the dry run and the edit budget; any requeue or
    failure before that leaves the gate open, so every attempt re-reads and needs an explicit false. Previously the
    event was flushed right after the read, so a later requeue left the gate cleared and the next attempt could
    write while Google reported pending edits. **R1 (N1 review finding, fixed):** once the marker was committed the
    gate used to stay cleared even when Google then definitively refused the write (429 / 4xx), so the 429's retry
    (or, after a 4xx, any later proposal) could write without a new explicit false. Now every definitive refusal
    after the write start (429, definitive 4xx, a `_Fail` of the write call, the post-commit `fix_disabled` requeue)
    appends `pending_gate_reopened` for the gates that attempt cleared, in the transaction that requeues / fails the
    fix (both or neither commit). The gate is cleared while `pending_gate_cleared` events outnumber
    `pending_gate_reopened` events (`_pending_gate_cleared`); history stays append-only (INSERT is what the M2.5
    triggers allow; nothing is updated or deleted). Ambiguous outcomes (5xx / timeout / read-back failure ->
    UNKNOWN) never reopen; the 4xx terminal outcome is unchanged. Whether Google ever sends an explicit false is
    unverified (P3.10); if it doesn't, the gate never clears by itself (fail safe).
  - **M3 follow-up (final closure, owner-approved options):**
    - *Exact attribution (option A).* Migration `a7e2c9d4b3f1` adds `gmb_audit_fix_events.related_fix_id` (UUID,
      nullable, no FK, partial index `ix_gmb_audit_fix_events_related`; existing rows stay NULL, nothing inferred;
      downgrade refused unless authorised). `_start_write` records it on every `pending_gate_cleared` (the waiting
      fix), and `_reopen_gates(fix, reason)` reopens exactly that fix's outstanding clearings: per resolved fix,
      clearings attributed to it minus reopenings attributed to it, one attributed `pending_gate_reopened` each —
      idempotent, never another waiting fix's, never a NULL-attributed one. No FK on purpose: the waiting fix may be
      deleted later, and `ON DELETE SET NULL` would UPDATE append-only events (refused by `gmb_fix_events_guard`).
      Before this, the R1 reopening used the attempt's in-memory list, and a reconciliation 24 h later could not
      tell which clearing was whose (the clearing event had to keep its read timestamp — an N1 requirement).
    - *Proven no-write reopens.* `_unchanged_after_write` — reached only after a successful, well-formed read
      matching exactly the original value with nothing pending — reopens the fix's clearings in the transaction of
      its FAILED `write_not_applied` transition (≥ 24 h after the write started). While UNKNOWN nothing is reopened
      and the UNKNOWN write keeps blocking the field across accounts; failed / malformed / pending / other-value /
      applied reads never reopen. Before, the gate stayed cleared for good after such a fix, and a later proposal
      (any account) could write without a fresh explicit false.
    - *Second received 401 (owner decision).* `_call` retries a write once after a forced refresh; if that retry
      gets a received HTTP 401 too (`GoogleAuthExpiredError`, raised only for status 401 by `_raise_classified`),
      the write path now fails `google_auth_failed` — the same outcome as a 401 after an earlier refresh — and
      reopens like any R1 refusal (`reason=write_unauthorized`). A refresh that fails in transit
      (`GoogleOAuthTransientError`), a timeout, a transport error or a malformed answer is not that type and stays
      ambiguous (UNKNOWN). No extra retry.
    - *Deployment order.* Apply `a7e2c9d4b3f1` before deploying this code (the ORM maps the column); both flags
      off.
  - **Rollout limitations (unchanged by this work; see the staging runbook and the M2.6 audit):** the database
    role is a shared superuser (M1: triggers don't bind it); the administrator identity of a resolution is not
    bound to admin-service (M2: shared `ADMIN_SERVICE_CREDENTIAL`); retention of resolution evidence needs a
    privacy decision; whether Google ever sends an explicit `hasPendingEdits: false` is unverified (P3.10 — if not,
    a post-resolution gate never clears and the field stays unwritable, fail safe); there are no metrics or alerts
    for fixes (manual log watch).
- **Retention.**
  - `delete_expired_metadata` never deletes an unresolved W5 fix (the executor passes its W5 predicate), a resolved
    fix, or a fix with history.
  - Content clearing is unchanged: the key, mask, marker, gates, status and events are metadata and stay.
  - Every stored key version stays required (`_claim_keyring`). The admin list's `key_versions_in_use` uses the
    same query (`stored_key_versions`): every version on any retained row (remediation L5).
- **Known open items:**
  - Retaining resolution evidence indefinitely needs a legal or privacy decision (D4 said 12 months for
    metadata).
  - A dedicated resolver role is an explicit grant decision.
  - The admin UI is not built.

## Google API notes

- Google's `locations.patch` reference doesn't say whether `updateMask=serviceItems` replaces or merges the list.
  Sendlo treats it as replacing the whole list.
- The structured service description has a hard 300-character limit. Custom-service limits (name 140, description
  250) are recommendations only. Content limits are P3.3.
- `metadata.canModifyServiceList` isn't documented further. Sendlo writes only when it's exactly `true`.
