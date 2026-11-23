# AI GMB Audit & Auto-Fix — P1 Implementation Report (and P2 plan)

| | |
|---|---|
| Date | 2026-11-23 |
| Scope | P1 only (owner decisions D1–D6, `AI_GMB_AUDIT_AUTOFIX_READINESS.md` §0) |
| Branches | Committed directly on `main` in both repos (backend parent `ef253f5`, web parent `043d23a`). **Not pushed, not deployed. No migration.** |
| Google writes added | **None.** No Google call and no AI call of any kind was added |
| Status | **P1 approved and committed on `main`. P2 not started: needs approval (§7) and blockers B1/B2** |

## 1. What P1 delivers

1. **Static, deterministic fix-mode table.** `gmb-service/app/services/audit/fix_modes.py` holds one entry per
   catalogue check (135), validated at import.
   - `GUIDED_EXISTING` (an existing Sendlo workflow) covers 44 checks.
   - `MANUAL_OUTSIDE` (fixed Google Business Profile steps) covers 73 checks.
   - `NONE` (informational) covers 18 checks.
2. **Additive `fix` field on every Action Center item:** `{mode, workflow: {key, label, available}, manual: {key,
   url, steps[]}}`.
   - The photo workflow follows `GMB_LOCATION_PHOTOS_ENABLED`. When the flag is off, the item falls back to the
     manual steps.
3. **Deep links** to the existing workflows: review replies, reply automation, posts, post series, photo upload,
   owner services, business details and reconnect Google.
4. **Manual Google Business Profile instructions** for everything Sendlo cannot or must not do (25 guidance
   topics). These always include business name, primary category, address, open/closed status, verification and
   Google-made edits. Each of those topics says that Sendlo never changes the item.
5. **Corrected photo capability labels.**
   - `GOOGLE_MEDIA_WRITE` is `SENDLO_AVAILABLE` ("Upload photos to Google with Sendlo"), because GMB-PHOTOS-1 exists
     and is on in production.
   - Logo and cover checks (PHO_003/004/012) no longer claim a Sendlo capability. P5 is not approved.
6. **Web Action Center integration.** Each card shows "Fix this in Sendlo" or "Fix this on Google", a workflow
   button, expandable steps and a link to Google's fixed Business Profile URL.
   - Photo upload is labelled as a mobile-app feature, because the web app has no photo screen.
   - Older backends without `fix` keep the previous behaviour.
7. **D3 compliance in the GMB audit surface** (§4).

## 2. Exact files changed

### Backend (`druvemedia/sendlo` → `backend/`)

| File | Change |
|---|---|
| `gmb-service/app/services/audit/fix_modes.py` | **New.** Fix-mode table, workflows, guidance text, `fix_metadata()`, `current_sendlo_action()`, import-time validation |
| `gmb-service/app/services/audit/registry.py` | `CATALOG_VERSION` `2026.10.2` → `2026.11.1`; `GOOGLE_MEDIA_WRITE` → AVAILABLE; `SUSPENDED_SENDLO_ACTIONS = {REVIEW_COLLECTOR}`; `visible_sendlo_action()`; `check()` refuses a suspended action |
| `gmb-service/app/services/audit/checks/reputation.py` | REV_001/003/004/005: `REVIEW_COLLECTOR` removed. REV_001/REV_002 recommendations say "each customer" instead of "satisfied/happy customers" |
| `gmb-service/app/services/audit/checks/photos_posts.py` | PHO_003/004/012: `GOOGLE_MEDIA_WRITE` removed |
| `gmb-service/app/services/audit/display_copy.json` | REV_001/REV_002 next steps; `GOOGLE_MEDIA_WRITE` copy no longer "Planned"; version `2026-11-23.autofix-p1` |
| `gmb-service/app/schemas/audit_center.py` | `action_dict(a, settings)`: adds `fix`; `sendlo_action` = current catalogue mapping |
| `gmb-service/app/api/v1/audit_center.py` | Passes settings to `action_dict` (3 call sites) |
| `gmb-service/app/schemas/audit.py` | Findings and `analysis.sendlo_actions` shown without suspended actions |
| `gmb-service/app/services/audit/report.py` | Same for the PDF narrative re-check |
| `gmb-service/tests/test_gmb_audit_display_copy.py` | SHA-256 pin of the shared copy file |
| `gmb-service/tests/test_gmb_autofix_p1.py` | **New.** 19 tests (§5) |
| `docs/GMB_AUDIT_ARCHITECTURE.md` | §3 header corrected (135 checks, `2026.11.1`); Sendlo-action column regenerated from code; §12 "Fix guidance" |
| `docs/GMB_FRONTEND_INTEGRATION.md` | §27.22 field list; new §27.26 contract |
| `docs/CHANGELOG.md` | 2026-11-23 entry |
| `docs/audits/AI_GMB_AUDIT_AUTOFIX_READINESS.md` | New §0 reconciliation; stale facts corrected |
| `docs/audits/REVIEW_COLLECTOR_GATING_REMOVAL_PLAN.md` | **New.** Step 3 plan (not implemented) |
| `docs/audits/AI_GMB_AUTOFIX_P1_REPORT.md` | **New.** This report |

### Web (`druvemedia/sendlo-frontend`)

| File | Change |
|---|---|
| `src/types/gmb.ts` | `GmbActionFix`, `GmbActionFixMode`, `GmbActionFixWorkflowKey`; optional `fix` on `GmbAuditAction` |
| `src/lib/gmbActions.ts` | `FIX_WORKFLOW_SECTIONS`, `fixWorkflowTarget()`, `GOOGLE_BUSINESS_PROFILE_URL` |
| `src/components/gmb/action-center.tsx` | `FixGuide` on each card; `onReconnect` passed down; old "Sendlo can help" line only when `fix` is absent |
| `src/lib/gmbAudit.ts` | `REVIEW_COLLECTOR` link target removed (D3) |
| `src/lib/gmb-audit-copy.json` | Same bytes as the backend copy file |
| `src/components/gmb/__tests__/gmb-audit-ux.test.tsx` | SHA-256 pin |
| `src/components/gmb/__tests__/gmb-audit.test.tsx` | The "planned action shown as text" test now uses a genuinely planned key (`GOOGLE_SERVICES_WRITE`) |
| `src/components/gmb/__tests__/gmb-autofix-p1.test.tsx` | **New.** 16 tests (§5) |

### Mobile (`druvemedia/sendlo-mobile`)

**No change, and no impact.** The app calls none of `/gmb/actions`, `/gmb/audits` or the copy file (grep: 0
matches). It does have photo upload, which is why the web card points photo actions at the mobile app.

## 3. Database and API impact

- **Database:** none. No migration, no new table or column, no write path changed.
  - Stored `gmb_audit_actions.sendlo_action` and `gmb_audits.findings` rows are untouched. They are re-mapped on
    read.
  - The action follow-up still copies the finding's `sendlo_action` into the row, unchanged.
- **API:** no new endpoint; same paths, status codes and envelope.

| Endpoint | Change | Compatible? |
|---|---|---|
| `GET /gmb/actions`, `GET/PATCH /gmb/actions/{id}` | **+`fix`** (additive). `sendlo_action` = current catalogue mapping: `REVIEW_COLLECTOR` → `null`; photo upload `SENDLO_FUTURE` → `SENDLO_AVAILABLE`; PHO_003/004/012 → `null` | Yes. Same shape; `null` was always a documented value |
| `GET /gmb/audits/{id}/findings` | A finding's `sendlo_action` is `null` where it was `REVIEW_COLLECTOR` | Yes |
| `GET /gmb/audits/{id}` | `analysis.sendlo_actions` drops `REVIEW_COLLECTOR` items | Yes |
| `GET /gmb/audits/{id}/report.pdf` | No Review Collector suggestion | Yes |
| New audits | `catalog_version: "2026.11.1"`; REV_001/003/004/005 and PHO_003/004/012 have no Sendlo action; REV_001/REV_002 text reworded | Yes. Outcomes, severities, scores and `rule_version`s unchanged |

Rollback: revert both branches. No data to undo.

## 4. Compliance changes (D3)

| Where | Before | After |
|---|---|---|
| Catalogue mapping | REV_001/003/004/005 → "Collect more reviews with Sendlo Review Collector" (which only sends 4–5★ customers to Google) | No Sendlo action; manual guidance `REVIEWS_ASK` |
| REV_001 fixed text | "Ask **satisfied** customers for reviews as part of your routine." | "Ask each customer for a review as part of your routine." |
| REV_002 fixed text | "…keep collecting reviews from **happy** customers." | "…keep asking each customer for a review." |
| Display copy | "Make asking **happy** customers for a review part of your routine." / "…keep asking **happy** customers for reviews." | "…each customer…" (both) |
| Review-request guidance (new) | — | "Ask each customer for a review — not only the customers you expect to be happy." "Never offer discounts, gifts or other rewards for reviews, and never ask for particular wording or a particular star rating." |
| Stored audits and actions | Could still show the collector | Hidden on every read path (API, PDF, Action Center) |
| Web | `REVIEW_COLLECTOR` linked to `/reviews` | No link |
| Guard | — | `check()` raises if any check is given a suspended action; tests assert that no catalogue check, workflow or display text recommends selective solicitation |

"each" rather than "every": the audit narrative validator rejects "every/all customers" as an unsupported claim,
and catalogue text must pass those rules without exemption (`test_the_whole_catalogue_passes_the_new_rules_without_exemption`).

The Review Collector itself is **unchanged**. Its routing fix and the AI-drafting pause are planned in
`REVIEW_COLLECTOR_GATING_REMOVAL_PLAN.md` and await approval.

## 5. Test results

Local runs only (Windows; throwaway `gmbtest-*` containers on 127.0.0.1; fake Google client and template AI, so no
real Google or AI call).

### Backend (gmb-service)

| Run | Result |
|---|---|
| New `tests/test_gmb_autofix_p1.py` + `test_gmb_audit_display_copy.py` | **37 passed** |
| All audit/Action Center suites (`test_gmb_audit*.py`, `test_gmb_audits_migration.py`) | 482 passed, 2 skipped, **2 failed** (pre-existing Windows timezone failures, identical to the 2026-11-22 baseline) |
| **Full gmb-service suite** | 4,063 passed, 20 skipped, **91 failed + 1 error. Exactly the same set as the recorded baseline** (Windows `tzset`/SIGTERM and AI-provider environment). **No new failure** |

What the new backend tests cover:

- Every check has exactly one valid fix mode (135 = catalogue). Only INFO checks and the observed-only trends are
  `NONE`; every actionable check is GUIDED or MANUAL.
- The table is validated at import (missing check, unknown guidance, flag-gated workflow without fallback).
- The D5 fields Sendlo must never modify are MANUAL, have no workflow, and their guidance says "Sendlo never…".
- No "planned" or "coming soon" wording; no extra modes or workflows.
- Guidance contains no links or contact details.
- Review Collector: suspended, never attached, refused by `check()`, hidden in stored findings and narratives.
- Review-request wording never selects happy customers.
- Photo label and gallery-vs-logo split; the flag fallback.
- **API (real app + Postgres):**
  - a real audit → every raised action has a GUIDED or MANUAL `fix`;
  - pre-P1 fields are all present and the only new key is `fix`;
  - list, get and patch all carry `fix`;
  - rows stored before P1 are re-mapped on read;
  - the photo flag changes the response;
  - an intruder gets 404 on get and patch and an empty list;
  - stored audits hide the collector.

### Web (sendlo-frontend)

| Run | Result |
|---|---|
| New `gmb-autofix-p1.test.tsx` | **16 passed** |
| All GMB component, lib and API tests | 1,492 passed |
| **Full suite** | 1,937 passed, **1 failed**: `retry-policy.test.ts` (Windows path backslashes vs its allow-list). It **fails identically on a clean checkout** (verified with `git stash`) |
| `tsc --noEmit` / `eslint` | clean / clean |

`analytics-view.test.tsx` failed once during a full run and passed on re-run and on the clean tree: timing
flakiness under load, in a file P1 does not touch.

What the new web tests cover:

- Every workflow key maps to a web target.
- Unknown, switched-off or prototype-named keys (`toString`) give no target.
- Each deep link lands on the right section and location.
- Manual steps toggle with `aria-expanded`.
- The Google link is always `https://business.google.com/` even if the server sends another URL, and opens with
  `target=_blank rel="noopener noreferrer"`.
- A manual fix can carry a related Sendlo screen.
- Photos are labelled mobile-only; a switched-off workflow explains the fallback.
- Reconnect starts the real OAuth flow.
- Nothing shows for NONE, verified-fixed or dismissed items.
- Old backend (no `fix`) → old line. With `fix` present the old line isn't repeated.
- No write request is made by any guidance interaction except reconnect.
- `auditActionTarget("REVIEW_COLLECTOR")` is null.

**Not run:** the web Playwright e2e/a11y suites (browsers not installed here) and a live check against production
or staging.

### Mobile

No impact, so nothing to test.

## 6. Remaining issues

| # | Issue | Severity | Owner / next step |
|---|---|---|---|
| R1 | **B1/B2 still open.** The consent screen publishing status is unverified (Console only). `6d4cbfa` is unmerged and undeployed (production runs `219bdf8`) | **Blocks P2** | Owner: publish the OAuth app; approve merge and deploy of `6d4cbfa` |
| R2 | The audit AI narrative (remote provider in production) could still word a review recommendation selectively. Lowered, because cited findings now say "each customer", but no validator rule yet | Medium | `REVIEW_COLLECTOR_GATING_REMOVAL_PLAN.md` RC-C4 (prompt `audit-8`) |
| R3 | The Review Collector still gates by rating in production, and AI review drafting is live | **High** (compliance) | Approve the RC plan (RC-C1 → RC-C4) |
| R4 | Audits stored before P1 keep `catalog_version 2026.10.2` and the old REV_001/REV_002 wording in `findings.recommendation` (historical record, never rewritten). Their free-text AI narrative may mention the collector. All expire within 30 days | Low | None. Expiry handles it |
| R5 | Web has no photo upload screen; photo actions point web users at the mobile app or Google | Low | Product decision (not in P1–P4) |
| R6 | `docs/architecture/00-current-state.md` still says "7 workers" for gmb-service (there are 8) | Low | Fix in the next doc pass |
| R7 | Web `retry-policy.test.ts` fails on Windows (path separators) | Low, pre-existing | Separate test fix |
| R8 | The pre-existing 91 Windows-environment failures in gmb-service make local full-suite runs noisy | Low, pre-existing | CI on Linux is the reference |
| R9 | Not verified in a browser or on staging. Committed on `main`, not pushed | — | Push and deploy need separate approval; staging check after deploy |

## 7. P2 implementation plan: business description (for approval, not started)

### 7.1 Preconditions

1. B1: the OAuth app is published (owner).
2. B2: `6d4cbfa` merged and deployed.
3. This P1 approved and committed.
4. The D6 entitlement details in §7.4 decided.

### 7.2 Scope

One fix kind, `DESCRIPTION` (`profile.description`), for checks PRF_002, PRF_003, PRF_004, PRF_005, REL_001,
REL_002 and REL_003. Their `fix.mode` becomes `AI_PROPOSAL`. The manual steps stay as the alternative.

Nothing else is written: no services, hours or attributes (P3/P4), no name or category.

### 7.3 Phases (each verified before the next; integration tests for every new endpoint)

| Step | Work | Notes |
|---|---|---|
| P2.1 | **Google client** `patch_location_description(validate_only)` → `PATCH locations/{id}?updateMask=profile.description[&validateOnly=true]`; read-back `get_location_profile` (readMask `profile,metadata`) | respx tests only. Never called live in CI |
| P2.2 | **Additive migration:** `gmb_audit_fixes` and `gmb_audit_fix_events` (readiness §10, trimmed to P2's columns) | Retention per D4: `before_value`, `proposed_value` and `approved_value` cleared at `content_expires_at` (≤ 30 days) with hashes kept; events kept 12 months (sweep). Exact downgrade. Join the existing gmb user purge and the location cascade (account-deletion guarantees preserved) |
| P2.3 | **Proposal service + AI:** description prompt from owner context, Google categories, locality and owner services only (no review text). Deterministic validator: ≤ 750 chars; no URL, phone or email; no promotional terms; fact grounding (every service, place, number or proper noun must trace to a supplied fact); anti-stuffing; language; forbidden topics | On AI failure the owner can write the text; owner text goes through the same validator. Token counts stored per proposal |
| P2.4 | **Endpoints:** `POST /gmb/actions/{id}/fixes`, `GET /gmb/fixes/{id}`, `GET /gmb/locations/{id}/fixes`, `PUT /gmb/fixes/{id}`, `POST …/regenerate`, `POST …/approve` (`expected_version`, `approved_value_hash`, `consent: true`), `POST …/reject`, `POST …/cancel`, `POST …/retry` | Ownership join (404 for foreign ids); rate limits; idempotency keys. **Consent record per approval (D2)** |
| P2.5 | **`gmb-fix-worker`:** claim → re-check owner, account, scope, verified profile and account restriction → precondition (fresh read hash equals `before_hash`, else STALE) → `validateOnly` → PATCH → read-back (`hasPendingEdits` → ACCEPTED_PENDING_GOOGLE, re-checked on backoff up to 30 days) → queue a re-audit | One EXECUTING per location (partial unique index); ≤ 6 edits/min per profile; UNKNOWN resolved by reading (PATCH is idempotent); 429 backoff; `invalid_grant` → FAILED `google_auth_failed`. New compose service, flag `GMB_FIX_ENABLED=false` by default |
| P2.6 | **Web FixPanel:** current vs proposed, editor with live checks, consent checkbox, approve, progress ("Sent to Google" / "Waiting for Google review" / "Live on Google" / "Verified by audit"), failure copy, retry/regenerate | Mobile is P7 (not approved) |
| P2.7 | **Verification:** one manual end-to-end run on a **Sendlo-owned test profile**, with owner approval, before enabling for anyone | No real customer profile is touched in testing |

### 7.4 D6: entitlement findings and accepted decisions

What exists today (verified):

- payment-service publishes `EntitlementChangedEvent`. Consumers in automation-service and instagram-service write
  `entitlement:{user_id}` (`subscription_active`, `plan_id`, `trial`, `limits`, `features`) into the **shared
  Redis (db 0, which all services use)**.
- Free users have no per-user entry.
- `PAST_DUE` keeps `subscription_active=true` for `SUBSCRIPTION_GRACE_PERIOD_DAYS` (3).
- gmb-service reads none of this today.
- There is **no GMB feature path** in `FEATURE_PATHS` and **no GMB metric** in `METRIC_REGISTRY`.
- Plan limits are per user per billing period, not per location per month.

**Accepted by the owner (2026-11-23)** for P2. This needs no new RabbitMQ consumer and no new service, and invents no
plan names:

- **Paid check:** read `entitlement:{user_id}` from the shared cache. `subscription_active == true` means paid.
  - If there is no entry, or the entry is inactive, the request is refused with 403 `PLAN_REQUIRED`.
  - It fails closed: a cold cache blocks proposals, never writes.
- **Monthly limit:** a gmb setting `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH` (default 20), counted from
  `gmb_audit_fixes` rows created by AI in the current UTC calendar month. A limit hit returns 429
  `PROPOSAL_LIMIT_REACHED`.
- Owner-written text does not count. Approval and execution are never limited.

Owner answers (2026-11-23):

- (a) **Trials count as paid** while `subscription_active=true`.
- (b) **The existing 3-day `PAST_DUE` grace period is acceptable.**
- (c) **No per-plan limit.** Start with 20 AI proposals per location per UTC calendar month, configurable in gmb
  (`GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH`). payment-service is not changed.
- (d) **Read the existing shared Redis entitlement cache. No RabbitMQ consumer is added. Fail closed when the cache
  entry is missing.**

### 7.5 Effort and risk

- Effort: about 1 new table pair, 1 worker, 9 endpoints, 1 prompt + validator, and 1 web panel. The largest P2 risk
  is policy, not load. Mitigations: per-change consent, no name/category writes, never re-applying a change Google
  reverted, a test profile only before release, and the flag off by default.

**STOP: P1 is committed on `main`. P2 needs explicit approval of this plan, and blockers B1/B2 cleared, before any P2
work.**
