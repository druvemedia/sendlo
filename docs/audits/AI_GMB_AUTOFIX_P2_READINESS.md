# AI GMB Auto-Fix — P2 (Business Description) Pre-Implementation Verification

| | |
|---|---|
| Date | 2026-11-23 |
| Type | Read-only verification. No code, commits, pushes, migrations, production/staging access, Google calls or flag changes |
| Backend read | `druvemedia/sendlo` `main` = `origin/main` = `896747e`, clean |
| Web read | `druvemedia/sendlo-frontend` `main` = `origin/main` = `364ec16`, clean |
| Recommendation | **GO to start P2 implementation on `main` (flag off, fakes only).** **NO-GO for any live Google write or production enablement** until the conditions in §9 are met |

Markers used below: **[V]** verified in code or git during this check. **[O]** owner-confirmed, not independently
verified. **[P]** proposal awaiting approval.

---

## 1. Verified facts vs owner-confirmed assumptions

| Item | Status | Basis |
|---|---|---|
| P1 backend commit `368a76a` on `origin/main` | **[V]** | `git merge-base --is-ancestor 368a76a origin/main` |
| P1 web commit `364ec16` on `origin/main` | **[V]** | same check, web repo |
| OAuth fix `6d4cbfa` on `origin/main` | **[V]**, already integrated via merge `896747e` (§3) | ancestor check |
| Google OAuth consent screen published ("In production") | **[O]** Owner-confirmed 2026-11-23. **Not independently verified** (Cloud Console only) | owner statement |
| Production runs `219bdf8`, so P1 and the OAuth fix are **not deployed** | **[V]** as of the 2026-11-23 read-only check earlier today; not re-checked now (no production access in this task) | earlier `ssh myserver` check |
| Production existing account's refresh token | **Unknown.** Tokens issued while the app was in Testing keep their 7-day life. Publishing does not extend them, so the account must reconnect once after publishing (`configuration-reference.md`, OAuth publishing note) | doc + Google behaviour |
| Entitlement cache contract | **[V]** (§4) | shared-lib, payment-service, consumers |
| D6 decisions (trials, grace, 20/location/UTC month, shared cache, fail closed, owner text exempt) | **[O]** accepted | owner |
| Description field rules (≤ 750 chars, no URLs) | Google help-centre text, read 2026-11-23 (readiness Appendix A); the API reference states no length limit | web |

## 2. Remote branch and commit status

| Repo | Local `main` | `origin/main` | Ahead/behind | Working tree | Other branches |
|---|---|---|---|---|---|
| backend | `896747e` | `896747e` | 0 / 0 | clean | none (local or remote) |
| web | `364ec16` | `364ec16` | 0 / 0 | clean | none |

Backend history on `main`:

```
896747e  Merge branch 'fix/gmb-oauth-invalid-grant' into main
├─ 6d4cbfa fix(gmb): handle expired Google OAuth refresh grants
368a76a  feat(gmb): Action Center fix guidance … (GMB-AUTOFIX-P1)
ef253f5  fix(account-deletion): harden V1.1 for release …
```

The remote feature branches were deleted after the push. No commit was reset, rebased, amended or cherry-picked
in this task.

## 3. OAuth fix (`6d4cbfa`) integration assessment

**Status: it is already integrated.** Merge `896747e` was made in the previous task, when the owner asked for
everything to be on `main`, and it was then pushed to GitHub. The question "can it be safely merged?" therefore
becomes "is the merged state sound?". The answer is **yes, with the caveats below**.

- **Files (18):**
  - `gmb-service/app/services/google_client.py` (+347: OAuth error-envelope parsing; `GoogleOAuthError` →
    `GrantInvalid` / `RefreshTokenMissing` / `Configuration` / `Transient` / `MalformedResponse`)
  - `oauth_service.py` (+203: `_retire_dead_grant` in an independent short transaction with row lock and
    compare-and-set; rotated-token persistence)
  - `api/v1/oauth.py`
  - `repositories/gmb_account_repository.py`
  - `gmb_post_publishing_service.py`
  - `location_photo_service.py`
  - `location_service.py`
  - `review_sync_service.py`
  - `workers/review_sync_worker.py`
  - docs: `GMB_FRONTEND_INTEGRATION.md`, `configuration-reference.md`
  - 7 test files (118 new tests)
- **Conflicts:** none. `GMB_FRONTEND_INTEGRATION.md` auto-merged, and P1 touches no OAuth file.
- **Dependencies:** none. No migration, no new package, no config variable. The Alembic head is still
  `e4d1b6c3a5f8`.
- **Tests on the merged tree** (2026-11-23, local): the full gmb-service suite gives **4,181 passed, 91 failed and
  1 error**, the same failure set as the recorded Windows environment baseline. The OAuth tests and the P1 tests all
  pass.
- **Behaviour change once deployed:**
  - `invalid_grant` becomes **409 `GOOGLE_AUTH_FAILED`** instead of 502;
  - the account is disconnected (a reconnect is required);
  - review sync stops retrying dead grants.

  Clients already handle 409 `ACCOUNT_DISCONNECTED`. `GOOGLE_AUTH_FAILED` is documented in
  `GMB_FRONTEND_INTEGRATION.md`, but **the web app's handling of the new code was not checked in this task**
  (risk R4).
- **Known remaining gap (not in that fix's approved scope):** `gmb_reply_generation_service.py` does not reference
  the new hierarchy (0 references). Reply publishing on a dead grant still surfaces as 502. It is safe (the account
  is retired by the refresh path), but inconsistent. **This does not block P2:** P2's worker uses the new types
  directly.
- **Risk:** the merged code is **not deployed**. Until it is, production keeps the 7-day failure mode, and P2
  cannot be verified live.

## 4. Entitlement cache findings

| Aspect | Verified behaviour | Source |
|---|---|---|
| Key | `entitlement:{user_id}` (string user UUID); free-plan key `entitlement:free_plan` | `shared-lib/sendlo_shared/cache/entitlement.py:24-37` |
| Value | JSON of `EntitlementCacheEntry`: `subscription_active: bool`, `plan_id: str|null`, `limits: dict[str,int]`, `features: dict`, `period_start`, `period_end` (ISO datetimes or null) | `cache/entitlement.py:41-62` |
| **`trial`** | **Not in the cache entry.** It exists only on `EntitlementChangedEvent`. Not needed: payment-service already sets `subscription_active=true` for status `TRIAL` (`subscription_service.py:863`) | payment-service |
| `subscription_active` rule | `status in (TRIAL, ACTIVE)`, or `PAST_DUE` with `grace_until` in the future (fails closed if `grace_until` is unset). Grace = `SUBSCRIPTION_GRACE_PERIOD_DAYS` (3) | `subscription_service.py:863-872`, `payment-service/app/core/config.py:83-86` |
| Writers | `EntitlementChangedEvent` → **two** consumers write the **same** key with identical content: automation-service `capability_cache_consumer` and instagram-service `watermark_cache_consumer` | `capability_cache_consumer.py:84-97`, `watermark_cache_consumer.py:48-62` |
| Serialization | `RedisClient.set_json` (`json.dumps`), entry built with `model_dump(mode="json")`; read with `get_json` + `EntitlementCacheEntry.model_validate` | `sendlo_shared/redis/__init__.py:41-46`, `entitlement.py:85-96` |
| **TTL** | **None.** `set_json` is called without `ttl_seconds`, so the key persists | consumers |
| Invalidation | Overwrite only, on every published lifecycle transition (12 publish sites in `subscription_service.py`, plus admin plan/override republish). Never deleted, including on account deletion | payment-service |
| Missing entry | Free users never get a per-user key. A user with an override but no subscription gets one with `subscription_active=false` | `entitlement.py` docstring |
| Redis | All services use the **same Redis db 0** (`REDIS_URL=redis://redis:6379/0` in every `.env.example`) | env files |
| gmb-service today | Reads none of this. `app/core/redis.py` has a `RedisClient` singleton ("rate limiting only"); `places_budget.py` uses an atomic Lua check-and-increment and fails closed when Redis is down | gmb-service |

**Read helper to use:** `sendlo_shared.entitlement.get_entitlement(redis_client, user_id)`, which returns `None`
when there is no entry.

Do **not** use `get_effective_limits`/`get_effective_features`. They fall back to the free plan, which is the
wrong direction for a paid-only gate.

**Fail-closed gate [P]:**

| Condition | Response |
|---|---|
| Entry missing | 403 `PLAN_REQUIRED` |
| `subscription_active=false` | 403 `PLAN_REQUIRED` |
| Redis error or unparsable entry | 503 `ENTITLEMENT_UNAVAILABLE`, logged; nothing generated |

**Staleness caveat (risk R2).**

- `subscription_active` is computed **when the event is published**. A `PAST_DUE` AUTO subscription is published
  as active with `grace_until`, and no event fires when the grace window passes. The key flips only when Razorpay's
  `halted`/`completed` webhook arrives. MANUAL subscriptions are force-expired by a sweep, which does publish.
- So the cache can say "active" past the 3-day grace. This is platform-wide existing behaviour; automation-service
  reads the same key the same way.
- Optional P2 mitigation [P]: also refuse when `period_end` is set and `now > period_end + 3 days`. A successful
  renewal publishes a new `period_end`, so this only blocks genuinely stale entries.
  Owner choice: **accept as is (recommended, consistent with the platform)** or add the guard.

**Proposal counter: feasible without payment-service changes or a RabbitMQ consumer [V/P].**

- **Source of truth is Postgres, not Redis.** Count `gmb_audit_fixes` rows where:
  - `gmb_location_id = :loc`;
  - `proposal_source = 'AI'`;
  - `ai_requested_at >= date_trunc('month', now() AT TIME ZONE 'UTC')`.
- **Serialisation.** Run it in the same transaction as the insert, after `SELECT … FROM gmb_locations WHERE id =
  :loc FOR UPDATE`. Two concurrent requests at 19/20 then cannot both pass. Index `(gmb_location_id,
  ai_requested_at)`.
- **Limit hit:** 429 `PROPOSAL_LIMIT_REACHED`, with `resets_at` = the first day of the next UTC month.
- **What counts:** every AI generation that is sent to a provider, including regenerate and provider failures,
  because they cost money. Owner-written text, edits, approval and execution are **not** counted.
- **Setting:** `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH` (int, default 20, `ge=0`; 0 disables AI proposals).
- This needs no new Redis key, no payment-service change and no consumer. Fix rows are kept 12 months (D4), so the
  monthly count is always complete.
- **Where the paid gate applies [P]:** at proposal creation **and** at approval, both API-side. The worker does not
  re-check the plan, because the approval and consent were already recorded while the user was entitled.
  Owner choice.

## 5. Google description API path

| Aspect | Verified state | P2 work |
|---|---|---|
| Client | `GoogleBusinessProfileClient` (`google_client.py`), the only Google caller; `httpx.AsyncClient(timeout=15.0)` (`:573`) | Add one method |
| Base URL | `gmb_business_information_base_url` = `https://mybusinessbusinessinformation.googleapis.com/v1` (`config.py`) | — |
| Resource name | Stored fully qualified (`accounts/{a}/locations/{l}`); `location_service._bare_location_resource` derives `locations/{l}` for v1 (`location_service.py:28`) | Reuse |
| Resource availability | `GmbLocation.google_location_resource` is Google Content and is **cleared when the location's 30-day content window expires**. Enabled+connected locations are refreshed every 7 days by review sync | P2 must refuse (409 `LOCATION_CONTENT_EXPIRED`) when it is null, like audits |
| Reads | `get_location` (narrow mask, no `profile`); `get_location_for_audit` (`_AUDIT_READ_MASK` includes `profile` and `metadata`, `:1353-1371`); `get_google_updated` (`:1373`) | Add a minimal read: `readMask=name,profile,metadata` |
| Pending edits | `metadata.hasPendingEdits` is already parsed by the audit snapshot (`snapshot.py:141,453`) | Use for read-back |
| **Write shape** | No `locations.patch` exists today. Required: `PATCH {base}/locations/{id}?updateMask=profile.description[&validateOnly=true]`, body `{"profile": {"description": "…"}}`, scope `business.manage` (granted). Template: `patch_local_post` (`:1285-1307`, `classify_errors=True, classify_invalid_request=True`) | New `patch_location_description(access_token, location_resource, description, validate_only)`; respx tests only |
| `validateOnly` | Documented by Google ("validated without actually updating … response will be empty if no errors") | Dry run before the real PATCH; counts as a request, not an edit (assumption, see R6) |
| Token refresh | `GmbOAuthService.get_valid_access_token` (expiry-gated) and `force_refresh_access_token` (after a live 401), both via `_refresh` (`oauth_service.py:188-260`) | Reuse |
| `invalid_grant` | `GoogleOAuthGrantInvalidError` (incl. `GoogleRefreshTokenMissingError`); the account is retired in an independent transaction before raising (`oauth_service.py:225-236`) | Worker: FAILED `google_auth_failed`, not retryable |
| 401 | `GoogleAuthExpiredError` (`_raise_classified`); existing pattern is one forced refresh + one retry (audit collector `:155-159`, photo publisher) | Same |
| 403 | `GooglePermissionDeniedError` | FAILED `permission_denied`, not retryable |
| 404 | `GoogleResourceNotFoundError` | FAILED `location_unavailable` |
| 429 | `GoogleRateLimitedError(retry_after_seconds)` | Re-queue at `retry_after` (bounded attempts) |
| 400/422 | `GoogleInvalidRequestError(status_code, google_status, field_paths)` (with `classify_invalid_request=True`) | FAILED definitive; show the field rule |
| OAuth transient/config | `GoogleOAuthTransientError` / `GoogleOAuthConfigurationError` / `MalformedResponse` | Re-queue (transient); FAILED + operator log (configuration) |
| **Ambiguous** | 5xx, timeouts and transport errors all raise a **plain `ExternalServiceException`** (`_request`, `:631-648`), so the caller cannot tell "not sent" from "sent, no answer" | Worker sets `google_request_started_at` before the PATCH. Any plain failure after that becomes **UNKNOWN**: read back, and if the new value is live it is APPLIED; if the old value is still there, re-queue (PATCH is idempotent); anything else is STALE |
| Quotas (Google) | 300 QPM per project; **10 edits/min per profile**; 10,000 Update Location requests/day | One EXECUTING fix per location (partial unique index) |

**No live Google call was made.**

## 6. Proposed schema and deletion-saga impact [P]

Current Alembic head: **`e4d1b6c3a5f8`**. The P2 migration is **additive only** (two new tables and their indexes),
with an exact downgrade that drops the indexes and tables in reverse order. No existing table is altered.

### 6.1 `gmb.gmb_audit_fixes`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `user_id` | uuid not null | owner (no cross-schema FK, same as audits) |
| `gmb_location_id` | uuid FK → `gmb_locations.id` **ON DELETE CASCADE** | matches `gmb_audits` / `gmb_audit_actions` |
| `action_id` | uuid FK → `gmb_audit_actions.id` **ON DELETE SET NULL** | actions expire before fix metadata does |
| `source_audit_id` | uuid FK → `gmb_audits.id` ON DELETE SET NULL | |
| `check_id` | varchar(32) | |
| `fix_kind` | varchar(32) | P2: `DESCRIPTION` only (code allow-list) |
| `status` | varchar(24) | `GENERATING`, `PROPOSED`, `APPROVED`, `EXECUTING`, `ACCEPTED_PENDING_GOOGLE`, `APPLIED`, `UNKNOWN`, `STALE`, `FAILED`, `REJECTED`, `CANCELLED`, `EXPIRED`, `SUPERSEDED`, `REVERTED_BY_GOOGLE` |
| `version` | int default 1 | optimistic concurrency |
| `proposal_source` | varchar(8) | `AI` / `OWNER` |
| `ai_requested_at` | timestamptz null | the quota counter's timestamp (AI only) |
| `ai_provider`, `ai_model`, `prompt_version` | varchar null | |
| `prompt_tokens`, `completion_tokens` | int null | cost tracking |
| `validation_codes` | jsonb null | rule codes only, no text |
| `update_mask` | varchar(64) | set by code: `profile.description` |
| `before_value` / `proposed_value` / `approved_value` | jsonb null | **Content tier:** cleared at `content_expires_at` |
| `before_hash` / `approved_value_hash` | char(64) | kept after clearing (D4) |
| `approved_by`, `approved_at`, `consent_text_version` | | consent record (D2) |
| `idempotency_key` | varchar(64) null, unique per (user, key) | |
| `claim_token`, `claimed_at`, `attempt_count`, `next_attempt_at` | | worker lease |
| `google_request_started_at` | timestamptz null | ambiguity marker |
| `failure_code`, `google_result_code` | varchar null | value-free |
| `applied_at`, `readback_checked_at`, `pending_recheck_until` | timestamptz null | |
| `content_expires_at` | timestamptz not null | ≤ 30 days (below) |
| `metadata_expires_at` | timestamptz not null | 12 months after creation (D4) |
| `created_at`, `updated_at`, `completed_at` | | |

Indexes:

- partial unique `(action_id)` where status is not terminal: one active fix per action;
- partial unique `(gmb_location_id)` where `status = 'EXECUTING'`: serialises edits per profile;
- `(status, next_attempt_at)`: worker poll;
- `(gmb_location_id, ai_requested_at)`: quota;
- `(user_id, gmb_location_id, created_at)`;
- `(content_expires_at)` and `(metadata_expires_at)`: sweeps.

### 6.2 `gmb.gmb_audit_fix_events` (append-only, no content)

`id`, `fix_id` FK → `gmb_audit_fixes.id` ON DELETE CASCADE, `from_status`, `to_status`,
`actor` (`OWNER|WORKER|SYSTEM`), `code`, `created_at`. Index `(fix_id, created_at)`.

### 6.3 Retention (D4)

- **Google content (`before_value`):** `content_expires_at` = the time of the Google read that produced it + `≤ 30`
  days (`GMB_FIX_CONTENT_RETENTION_DAYS`, max 30).
- **Owner-approved text:** cleared in the same window. `approved_value` and `proposed_value` are cleared at the same
  `content_expires_at`; if the fix is applied, that is `min(content_expires_at, applied_at + 30 d)`.
- **Hashes kept.** The pending-edit read-back compares the hash of Google's value with `approved_value_hash`, so
  verification works after the plaintext is cleared.
- **Proposals expire** (`EXPIRED`) after `GMB_FIX_PROPOSAL_MAX_AGE_DAYS` (default 7, well under 30), so an approved
  value always exists when the worker sends it.
- **Event metadata:** fix rows (after clearing) and event rows are deleted at `metadata_expires_at` (12 months),
  subject to the pending legal/privacy review. This is the only hard delete, and it is a retention sweep, not part
  of the account-deletion saga.
- Reads hide expired content immediately, before the sweep runs (the existing audit pattern).

### 6.4 Account deletion (account-deletion decision D6, 2026-11-06: retain history, remove access)

The gmb step (`admin_purge_service.py`) revokes grants, destroys credentials, detaches the Google identity, stops
future work and **retains** every location-scoped table (`_RETAINED_TABLES`). P2 must:

1. Add `gmb_audit_fixes` and `gmb_audit_fix_events` to `_RETAINED_TABLES` (counted, not deleted).
2. Add a **stop** step in the same transaction:
   - fixes in `GENERATING`, `PROPOSED`, `APPROVED`, `STALE` or `UNKNOWN` become `CANCELLED`, with
     `failure_code = ACCOUNT_DELETED`;
   - an event row is written for each.
3. Leave in-flight `EXECUTING` and `ACCEPTED_PENDING_GOOGLE` rows to the worker. The credentials are already
   destroyed, so the worker's pre-write re-check (account connected, token present) fails them with
   `account_disconnected`. No Google call is possible.
4. Add the test the current purge suite lacks: every location-scoped table is either retained or stopped (an
   enumeration test against `Base.metadata`).

None of this deletes historical rows, so the D6 historical-retention guarantee holds. The 30-day content clearing
and the 12-month metadata sweep are normal retention, just as audits already expire after 30 days.

- **Location cascade:** deleting a location (an existing admin path) cascades to fixes and events, consistent with
  audits and actions.
- **Ownership on every read and write:** `fix.user_id = caller` and `GmbAccount.user_id = caller` through the
  location (the `gmb_audit_action_repository._owned` pattern). After deletion the account's identity is detached,
  so the old owner and any new owner see 404.
- **Account restriction:** use `app.core.account_restriction.restriction_gate` (fail closed when enforcement is on,
  as `reply_automation_worker` does). Restricted owners can't create or approve, and the worker skips them.

## 7. Exact P2 implementation sequence (each step verified before the next; all on `main`)

| # | Step | Verify before moving on |
|---|---|---|
| P2.0 | Config: `GMB_FIX_ENABLED=false`, `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH=20`, `GMB_FIX_CONTENT_RETENTION_DAYS=30` (max 30), `GMB_FIX_PROPOSAL_MAX_AGE_DAYS=7`, `GMB_FIX_MAX_ATTEMPTS=3`, `GMB_FIX_AI_PROVIDER=template` | config tests; `configuration-reference.md` |
| P2.1 | Google client: `patch_location_description(validate_only)` + `get_location_profile` | respx: request shape, mask, `validateOnly`, every error class, URL/token redaction in logs |
| P2.2 | Migration (additive, exact downgrade) + models + repositories | migration up/down test against a real Postgres (existing `test_*_migration.py` pattern) |
| P2.3 | Entitlement gate + quota counter | unit: missing, inactive, Redis down, malformed (all closed); trial (active); concurrency at 19/20 with two real sessions; UTC month boundary; owner text not counted |
| P2.4 | Description proposal: prompt (owner context + Google categories + locality + owner services; **no review text**) + deterministic validator + owner-text path | validator corpus: length, URL/phone/email, promotional terms, unsupported facts, numbers, stuffing, forbidden topics, language; provider failure lets the owner write |
| P2.5 | API: `POST /gmb/actions/{id}/fixes`, `GET /gmb/fixes/{id}`, `GET /gmb/locations/{id}/fixes`, `PUT /gmb/fixes/{id}`, `POST …/regenerate`, `…/approve` (`expected_version`, `approved_value_hash`, `consent:true`), `…/reject`, `…/cancel`, `…/retry`; additive `fix.mode = "AI_PROPOSAL"` for PRF_002–005 and REL_001–003 only when `GMB_FIX_ENABLED` | **integration test for every endpoint**: auth, ownership (404), versions, idempotency, plan gate, quota, consent required, rate limits |
| P2.6 | `gmb-fix-worker` (new compose service, same image): generate → execute (re-check, precondition hash, `validateOnly`, PATCH, read-back) → pending recheck → UNKNOWN reconcile → sweeps → re-audit enqueue | fake Google: success, pending edits, reverted by Google, 401 refresh, `invalid_grant`, 403, 404, 429, timeout after send, crash after `google_request_started_at`, STALE, one EXECUTING per location |
| P2.7 | Account-deletion integration (§6.4) + table-enumeration test | `test_admin_purge.py` extended; saga still idempotent |
| P2.8 | Web FixPanel (current vs proposed, editor with live rules, consent checkbox, progress, failure copy, retry/regenerate, quota display) | vitest + MSW; tsc/eslint |
| P2.9 | Docs: architecture §12, integration contract, CHANGELOG, configuration reference, runbook (worker) | doc review across *every* doc describing the surface |
| P2.10 | Release gate (needs separate approval): deploy, owner reconnect, a single live run on a **Sendlo-owned test profile**, then enable the flag | §9 conditions |

## 8. Blockers, risks and test plan

### Blockers (to enable in production; none blocks starting the code)

| # | Blocker | Owner |
|---|---|---|
| B1 | Consent screen published: **[O] owner-confirmed**. To be evidenced after deploy: a new `gmb_account.connected` log line **without** `refresh_token_expires_in` | Owner (reconnect); read-only log check with approval |
| B2 | `896747e` (P1 + OAuth fix) **not deployed**; production is on `219bdf8` | Owner approval to deploy |
| B3 | **No dedicated test profile is recorded.** `GMB_AUDIT_ARCHITECTURE.md` shows earlier live (read-only) audit validation on a "Druve" profile (possibly the owner's own business) and a "Skyra" profile. The owner must name a profile they own and agree to a real description change on it. P2.10 must never test on a customer profile | Owner |
| B4 | Legal/privacy review of the 12-month metadata retention and of keeping hashes of Google content (D4 says it is "subject to final review") | Owner/legal |

### Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | Policy: an AI description invents facts or stuffs keywords, and Google acts on the whole project | fact-grounding validator; per-change consent; no name/category writes; flag off; test profile first |
| R2 | Entitlement cache stays "active" after grace for AUTO `PAST_DUE` (§4) | accept (platform-consistent) or add the `period_end + 3 d` guard (owner choice) |
| R3 | Both cache writers down → entries stale (not missing) | existing platform risk; consumers' health is already monitored by their compose services |
| R4 | The web app may not yet map the new 409 `GOOGLE_AUTH_FAILED` from `6d4cbfa` | check in P2.8 (read-only now; not verified in this task) |
| R5 | `google_location_resource` expires for locations not enabled for automation | refuse with 409 `LOCATION_CONTENT_EXPIRED` (the audit precedent) |
| R6 | Whether `validateOnly` counts against the 10 edits/min limit is undocumented | treat it as one request toward the per-location budget (≤ 6/min) |
| R7 | Owner edits on Google between proposal and execution | `before_hash` precondition re-read just before the PATCH → STALE, never a blind write |
| R8 | Google holds or reverts the edit | `ACCEPTED_PENDING_GOOGLE` → recheck up to 30 days; `REVERTED_BY_GOOGLE` is shown and never re-applied (policy: no automatic reverting of Google changes) |
| R9 | The local test DB is polluted (≈ 1,160 leftover locations), making one worker test order-dependent | run new worker tests with their own isolated locations; note for CI |

### Test plan summary

- **Unit:** validator corpus; entitlement gate matrix; quota maths and UTC month boundary; state machine
  transitions; error-class mapping.
- **Client:** respx for the PATCH/GET shapes, `validateOnly`, every error, and log redaction.
- **Integration (real Postgres/Redis, fake Google, template AI):** every endpoint (auth, ownership, versions,
  idempotency, gate, quota, consent); worker end-to-end, including crash and UNKNOWN recovery, STALE, pending edits
  and revert; concurrency (double approve, two proposals at 19/20, two fixes on one location); migration up/down;
  account-deletion stop step and the table-enumeration test; retention sweeps (content cleared and hashes kept at
  30 days; metadata deleted at 12 months).
- **Web:** FixPanel states, consent required, diff, failure copy, quota-reached copy, old-backend fallback.
- **Never in CI:** a live Google call. The live test (P2.10) is manual, on a Sendlo-owned profile, with approval.

## 9. GO / NO-GO

**GO to start P2 implementation** (P2.0–P2.9) on `main`:

- the code base is clean and on one branch;
- the OAuth hierarchy P2 depends on is in `main`;
- the entitlement gate and quota need no payment-service change and no new consumer;
- the Google write path is a small, well-patterned addition;
- the schema and deletion integration fit the existing patterns and D6.

**NO-GO for any live Google write or production enablement** until all of the following hold:

1. `896747e` (or later) is deployed (B2);
2. the production account has reconnected after publishing, evidenced by the log check in B1;
3. a Sendlo-owned test profile exists and the P2.10 live run passes (B3);
4. the owner chooses for R2 (stale-grace guard or not) and for the plan-gate placement (§4: creation + approval,
   worker exempt);
5. D4's legal review is acknowledged (B4).

**Decisions needed with the P2 approval:**

- (a) R2 guard: yes or no.
- (b) Plan gate at creation + approval, with the worker exempt.
- (c) The quota counts every provider call, including failures and regenerations.
- (d) Proposal maximum age of 7 days.
