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
| P3.7.1 | Audit F1: reconciliation crash safety; [staging runbook](../operations/gmb-services-fix-staging-runbook.md) | Implemented, uncommitted; flags off |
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
  skips locked rows, and adds one attempt.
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
- New observation: the active-fix guard is per Action Center item, so two services fixes for one location can be in
  flight at once. Whether that is safe depends on what Google's read returns during a pending review, which is
  unverified (P3.10).

## Google API notes

- Google's `locations.patch` reference doesn't say whether `updateMask=serviceItems` replaces or merges the list.
  Sendlo treats it as replacing the whole list.
- The structured service description has a hard 300-character limit. Custom-service limits (name 140, description
  250) are recommendations only. Content limits are P3.3.
- `metadata.canModifyServiceList` isn't documented further. Sendlo writes only when it's exactly `true`.
