# GMB OAuth `invalid_grant`: Root Cause Audit and Fix Feasibility Report

| | |
|---|---|
| **Incident date** | 2026-11-03 |
| **Audit date** | 2026-11-03 |
| **Service** | `gmb-service` (API process; workers share the same code paths) |
| **Mode** | Read-only audit. No source, configuration, database, credential, or production changes were made. |
| **Production access** | **None.** No production logs beyond the excerpt in the incident brief, no production database, no Google Cloud Console. |

Notation used throughout:

- **[FACT]** — read directly from repository code, with file and line.
- **[LOG]** — taken from the incident log excerpt.
- **[PROBE]** — reproduced locally by running real repository functions with synthetic input (no network, no DB).
- **[INFERENCE]** — reasoned from facts; not directly observed.
- **[EXTERNAL]** — Google's documented OAuth behaviour, not verifiable from this repository.

All paths are relative to the `backend/` repository root unless they start with `sendlo-frontend/` or `sendlo-mobile/` (sibling repositories under `C:\Project\`).

---

## 1. Executive summary

**What is happening.** `GET /api/v1/gmb/accounts/{id}/locations` refreshes the stored Google access token *before* calling any Business Profile API. Google's token endpoint rejects the stored **refresh token** with `invalid_grant`. The refresh path wraps this in a generic `ExternalServiceException`, which the shared handler returns as **HTTP 502 `EXTERNAL_SERVICE_ERROR`**. The endpoint never reaches Google's Business Profile APIs.

**What is confirmed:**

1. **Execution path (CONFIRMED).** `discover_locations` → `get_valid_access_token` → `_refresh` → `refresh_access_token` → `POST https://oauth2.googleapis.com/token` → 400 → `ExternalServiceException` → 502. The 100–135 ms latency is consistent with one DB read plus one round trip to Google's token endpoint.
2. **Google is rejecting this account's refresh token (CONFIRMED by log + code).** The only request to `oauth2.googleapis.com/token` on this path is a `grant_type=refresh_token` call. `invalid_grant` on that grant means Google considers the refresh token invalid, expired, or revoked. It is not an availability failure.
3. **Five handling defects are confirmed in code.** They don't cause the token to die, but they turn a dead token into a persistent, misleading, repeating 502:
   - **(a)** A permanent authorization failure is classified as a transient upstream failure (502).
   - **(b)** The diagnostic `error_description` from Google is discarded, so the logs cannot tell *why* the token was rejected.
   - **(c)** When the *proactive* refresh fails, the account is never marked disconnected, so it keeps failing on every request and every worker cycle.
   - **(d)** `discover_locations` is the only Google-calling service path that does not check `account.connected`.
   - **(e)** The web client auto-retries 502 on this endpoint and shows "Sendlo is temporarily unavailable" instead of a reconnect prompt.

**What is not confirmed: why Google invalidated the token.** Candidate causes, none verifiable without production or Google Cloud Console access:

- the user revoked Sendlo's access in their Google Account;
- Sendlo's own disconnect revoked it;
- the OAuth consent screen is in **Testing** status, where refresh tokens expire after 7 days;
- the OAuth client credentials changed after the token was issued;
- Google's per-user refresh-token limit was exceeded.

The code drops the one field (`error_description`) that would help narrow this down.

**Is it fixable?** Yes. The affected account(s) recover through **reauthorization alone**. `prompt=consent` guarantees a fresh refresh token and the upsert overwrites the dead one. **Code changes are needed** so that this failure is classified, surfaced, and stopped correctly, not to restore the token. A **production configuration change** is needed only if the consent screen turns out to be in Testing.

**Verdict: FIXABLE — ROOT CAUSE NOT YET CONFIRMED** (confidence MEDIUM). See §17.

---

## 2. Incident evidence and timeline

### 2.1 Observed evidence [LOG]

| Observation | Source |
|---|---|
| `service: gmb-service`, `logger: gmb-service.google_client`, `message: google_api.error`, `google_error: {status: 400, message: invalid_grant, url: https://oauth2.googleapis.com/token}` | Incident log |
| `error_code: EXTERNAL_SERVICE_ERROR`, `path: /api/v1/gmb/accounts/{id}/locations`, `status_code: 502` | Incident log |
| `/health` → 200; `/api/v1/gmb/accounts` → 200; several `/api/v1/gmb/locations/{id}/posts` → 200 | Incident brief |
| Locations endpoint fails repeatedly, in ~100–135 ms | Incident brief |
| Whether one or several accounts are affected is not established | Incident brief |

### 2.2 Reproduction of the log shape [PROBE]

Google's token endpoint returns errors in the RFC 6749 §5.2 shape, `{"error": "invalid_grant", "error_description": "..."}`, where `error` is a **string**. The Business Profile APIs instead use `{"error": {"code": ..., "message": ...}}`. A synthetic response in the token-endpoint shape was fed through the real `GoogleBusinessProfileClient._log_error` and `_safe_google_error_detail`:

```text
logged google_error = {'status': 400, 'code': None, 'message': 'invalid_grant', 'url': 'https://oauth2.googleapis.com/token'}
exception detail    = 'unexpected response shape'
```

This matches the incident log field for field. It confirms that:

- the log line came from the OAuth token endpoint, not a Business Profile endpoint;
- `error_description` is silently dropped;
- the API error message returned to the client reads `Google API request to https://oauth2.googleapis.com/token failed (status=400): unexpected response shape`.

The probe script lives outside the repository, in the session scratchpad. It made no network or database calls.

### 2.3 Timeline

Only a single-day excerpt (2026-11-03) is available, with no per-line timestamps, no request IDs, and no account identifiers. A real timeline needs the evidence listed in §15. In particular:

- the first occurrence of `google_api.error … oauth2.googleapis.com/token` per account;
- the account's last successful connect (`gmb.oauth_states.used_at`);
- the account's last successful refresh (`gmb.gmb_accounts.last_refreshed_at`).

### 2.4 Why the other endpoints are healthy [FACT]

| Endpoint | Calls Google? | Evidence |
|---|---|---|
| `GET /health` | No (dependency check only; documented "Always HTTP 200, even when degraded") | `docs/operations/runbook.md:183` |
| `GET /gmb/accounts` | No; DB read via `GmbAccountRepository.list_for_user` | `gmb-service/app/api/v1/oauth.py:112-121`, `gmb-service/app/repositories/gmb_account_repository.py:89-91` |
| `GET /gmb/locations/{id}/posts` | No; DB read via `GmbPostGenerationService.list_for_location` | `gmb-service/app/api/v1/posts.py:162-194` |
| `GET /gmb/accounts/{id}/locations` | **Yes**: token refresh (if due), then `accounts.list`, then `locations.list` | `gmb-service/app/services/location_service.py:286-358` |

A healthy `/health` and healthy DB-only endpoints say nothing about the validity of any stored Google grant.

---

## 3. Confirmed technical execution path

```text
GET /api/v1/gmb/accounts/{account_id}/locations
 └─ locations.list_locations                         gmb-service/app/api/v1/locations.py:34-47
     (rate limit: 10/60s per client IP, scope gmb-locations-discover, :23-25)
     └─ LocationService.discover_locations           gmb-service/app/services/location_service.py:286-358
         ├─ accounts.get_by_id + ownership check     :295-297   ← NO `account.connected` check
         └─ GmbOAuthService.get_valid_access_token   gmb-service/app/services/oauth_service.py:124-139
             (refresh if token_expires_at <= now + TOKEN_REFRESH_BEFORE_EXPIRY_SECONDS, default 300 s)
             └─ GmbOAuthService._refresh             :153-176
                 ├─ no refresh_token? → ExternalServiceException (502)   :159-162
                 └─ GoogleBusinessProfileClient.refresh_access_token     gmb-service/app/services/google_client.py:567-580
                     POST {GMB_OAUTH_TOKEN_URL} grant_type=refresh_token, client_id, client_secret
                     └─ _request(classify_errors=False)                  :413-475
                         ├─ raise_for_status → HTTPStatusError(400)
                         ├─ _log_error → "google_api.error"              :395-411   ← matches [LOG]
                         └─ raise ExternalServiceException(...)          :454-457
 └─ shared AppException handler                      shared-lib/sendlo_shared/exceptions/handlers.py:33-49
     ExternalServiceException.status_code = 502, error_code = EXTERNAL_SERVICE_ERROR
                                                     shared-lib/sendlo_shared/exceptions/__init__.py:84-91
 └─ get_db session: rollback (nothing was written)   shared-lib/sendlo_shared/database/__init__.py:48-61
```

[INFERENCE] The path fails before `list_business_accounts` ([google_client.py:609-637](../../gmb-service/app/services/google_client.py)), so no Business Profile API is called and no location data is touched. This also means the Business Profile API access-approval status is irrelevant to this symptom.

### 3.1 Other callers that hit the same refresh path [FACT]

The same `_refresh` runs from every Google-calling path. A dead refresh token therefore produces identical `google_api.error` lines from workers too. The incident line alone does not prove the API process emitted it, although the paired `app_exception` line with the locations path does.

| Caller | Proactive refresh | Forced refresh after 401 | Gates on `connected` |
|---|---|---|---|
| `LocationService.discover_locations` | `location_service.py:299` | none | **No** |
| `LocationService._sync_profile` / `_fetch_profile_with_retry` | `:449`, `:516` | `:550` | via callers |
| `ReviewSyncService._fetch_page` | `review_sync_service.py:164` | `:177` | worker `review_sync_worker.py:98-100` |
| Review-sync worker discovery refresh | via `discover_locations` | none | worker gate |
| Post publishing / Google actions | `gmb_post_publishing_service.py:1060,1075,1302,1317` | `:1069,1082,1311,1324` | `:802`, `:1256` |
| Reply generation/publishing | `gmb_reply_generation_service.py:847,860` | `:854,869` | `:798`, `:1614`, `:2020` |
| Publication verification | `gmb_post_publication_verification.py:407` | `:421` | `:397` |
| Location photos | `location_photo_service.py:148` | `:152` | `:203`, `:653` |
| Audit collector | `audit/collector.py:165` | `:159` | `gmb_audit_service.py:74,169` |

---

## 4. Root-cause hypothesis matrix

| # | Hypothesis | Status | Evidence | What would change the status |
|---|---|---|---|---|
| A | Refresh token invalid, revoked, or expired at Google | **LIKELY** (proximate cause) | [LOG] 400 `invalid_grant` from the token URL. [FACT] The only token-URL call on this path is `grant_type=refresh_token` (`google_client.py:567-580`). [EXTERNAL] On a refresh grant, `invalid_grant` means the refresh token is invalid, expired, or revoked, or was issued to a different client. | Google's `error_description` for the failing request (currently discarded, §6.2). Per-account DB state (§15). |
| A1 | Sub-cause: the user revoked access in their Google Account | POSSIBLE | Nothing in the repo can observe this. | Ask the affected user. Google's `error_description` "Token has been expired or revoked." is consistent with it. |
| A2 | Sub-cause: Sendlo's own disconnect revoked the grant, and something still refreshes it | POSSIBLE | [FACT] `disconnect` revokes the stored access token (`oauth_service.py:108-122`, `google_client.py:582-593`). [EXTERNAL] Revoking an access token also revokes its refresh token. [FACT] The row is kept with `connected=False` (`gmb_account_repository.py:93-95`), and `/gmb/accounts` still returns it (`:89-91`). [FACT] `discover_locations` does not check `connected` (`location_service.py:295-299`). [FACT] Web `useGmbReviewSync` calls `useGmbLocations(accountId)` without the `connected` gate (`sendlo-frontend/src/hooks/gmb/useGmbReviews.ts:64-66`). | Check `connected` on the failing account. If `false`, A2 is confirmed. |
| A3 | Sub-cause: the 6-month-unused rule or the per-user refresh-token limit | UNLIKELY | [INFERENCE] Review sync refreshes roughly every 30 min for accounts with enabled locations. [FACT] `prompt=consent` mints a new refresh token on every connect (`google_client.py:525-545`), so the per-user limit would need many reconnects of the same Google identity. | Count of `oauth_states` rows with `used_at` for that user. |
| B | OAuth consent screen is External + **Testing**, so refresh tokens expire after 7 days | **UNKNOWN** | [FACT] Neither the repo nor its docs state the GMB consent-screen publishing status (search in §16). Requested scopes are `openid email https://www.googleapis.com/auth/business.manage` (`config.py:69-72`). [EXTERNAL] Testing-mode External apps get 7-day refresh tokens for scopes beyond basic profile. Beta status alone is not evidence either way. | Google Cloud Console → OAuth consent screen → Publishing status. Supporting signature: failures begin about 7 days after the account's last successful connect. |
| C | OAuth client configuration mismatch | POSSIBLE (low) | [FACT] Exchange (`google_client.py:547-565`) and refresh (`:567-580`) read the same `settings.gmb_client_id`/`gmb_client_secret`. Within one process they cannot diverge. [FACT] The API container loads `./gmb-service/.env` (`docker-compose.yml:220-232`). [EXTERNAL] An **empty or unknown** client ID yields `invalid_client`/`invalid_request`, not `invalid_grant`, so an unset `GMB_CLIENT_ID` is ruled out for this symptom. A mismatch is only possible if the credentials were **switched to a different OAuth client** after tokens were issued. [FACT] The local `gmb-service/.env` is empty (0 bytes); production values were not and must not be inspected here. | Deployment history of `GMB_CLIENT_ID` (compare IDs only, never secrets). If changed, every account connected before the change fails. That would be a system-wide pattern. |
| D | Persistence bug overwrites a valid refresh token | **RULED OUT** for null-overwrite. POSSIBLE (low) for stale preservation. | [FACT] A null refresh token never overwrites a stored one (`gmb_account_repository.py:61-62`). Covered by `tests/test_oauth_service.py::test_reconnect_without_new_refresh_token_keeps_existing_one`. [FACT] Refresh never touches `refresh_token` (`oauth_service.py:170-176`). [FACT] Commit happens at request end; a failure rolls back with nothing to lose (`database/__init__.py:48-61`). [FACT] An encryption key mismatch would raise Fernet `InvalidToken` on read (`shared-lib/sendlo_shared/security/encryption.py:47-50`), giving a 500 rather than `invalid_grant`, so it is ruled out for this symptom. Residual: if Google ever omitted a new refresh token on reconnect *after* a revocation, the old revoked one would be kept. `prompt=consent` + `access_type=offline` (`google_client.py:540-541`) is documented to prevent this. | None needed for the incident. Add a regression test for disconnect → reconnect (§11). |
| E | Concurrent refresh causes the failure | **RULED OUT** as cause. CONFIRMED that no lock exists. | [FACT] No lock around `_refresh`. The API process and up to 9 worker containers can refresh the same account at once. [FACT/EXTERNAL] Google does not rotate refresh tokens on `grant_type=refresh_token` (`google_client.py:568-569`). Concurrent refreshes yield two valid access tokens and a harmless last-writer-wins on `access_token`/`token_expires_at`. They cannot cause `invalid_grant`. | None needed. |
| F | Error handling misclassifies a permanent auth failure as an upstream outage | **CONFIRMED** | §6. | n/a |
| G | Frontend retries amplify, and the UI misreports the failure | **CONFIRMED** | Web retries a 502 on this query once after 3 s (`sendlo-frontend/src/lib/gmbReadRetry.ts:21-26,41-43`), on the stated assumption that a 502 "never reached the service", which is false here. 502 copy: "Sendlo is temporarily unavailable" (`sendlo-frontend/src/lib/gmbErrors.ts:205-211`). The reconnect copy already exists but is only reachable through `errors[].reason` on live-post actions (`:242-245`). Mobile does not retry (`sendlo-mobile/src/hooks/use-gmb.ts:88-92`). | n/a |
| H | One account vs. system-wide | **UNKNOWN** from the provided evidence. Determinable read-only. | §7. | Run the queries in §7.2. |

---

## 5. OAuth token lifecycle and persistence

| Stage | Where | Behaviour [FACT] |
|---|---|---|
| Authorization URL | `google_client.py:525-545` | `access_type=offline`, `prompt=consent`, `include_granted_scopes=true`, scopes from `GMB_OAUTH_SCOPES`, `redirect_uri` from `GMB_REDIRECT_URI`, CSRF `state` from `oauth_states` (`oauth_service.py:36-46`). |
| Callback | `api/v1/oauth.py:75-109` | Public route, rate-limited 20/60s. Maps `UnauthorizedException`→`invalid_state`, `ConflictException`→`gmb_already_connected`, `ExternalServiceException`→`token_exchange_failed`. |
| Code exchange | `oauth_service.py:58-103` → `google_client.py:547-565` | State burned before the exchange (`:68`). Requires `access_token`. `refresh_token` optional. Identity from userinfo `sub`. |
| Persist | `gmb_account_repository.py:24-76` | `SELECT … FOR UPDATE` by `google_user_id` (`:81-87`). Conflict if actively connected to another user. Sets `connected=True`. Overwrites `refresh_token` only when non-null (`:61-62`). |
| Encryption at rest | `models/gmb_account.py:45-55` + `shared-lib/sendlo_shared/security/encryption.py:32-50` | Fernet `EncryptedString` on both tokens, keyed by `TOKEN_ENCRYPTION_KEY`. |
| Retrieve | `GmbAccountRepository.get_by_id` (`:78-79`) | Decrypted transparently on load. |
| Proactive refresh | `oauth_service.py:124-139` | Only if `token_expires_at` is within 300 s or past. Otherwise the stored access token is used as-is. |
| Forced refresh | `oauth_service.py:141-151` | Called after a live 401 by several services (§3.1). |
| Refresh persistence | `oauth_service.py:170-176` | Updates `access_token`, `token_expires_at`, `last_refreshed_at`. Flushed; committed by the request/worker session. `refresh_token` unchanged. |
| Invalidation (user action) | `oauth_service.py:108-122` | Best-effort revoke of the **access token**, then `connected=False`. The encrypted tokens remain in the row. |
| Invalidation (automatic) | `review_sync_service.py:92-104` | **Only** when the forced refresh after a 401 fails (`:176-180`), and on **any** `ExternalServiceException`, including transient failures. **Not** when the proactive refresh at `:164` fails. |

### 5.1 Lifecycle defects relevant to this incident

1. **Dead grants are never retired on the most common path [CONFIRMED].** Access tokens last about an hour. After that, every caller hits the proactive refresh, not the 401 → forced-refresh path. In `ReviewSyncService._fetch_page` that call (`review_sync_service.py:164`) sits **outside** the `try` that leads to `_mark_account_disconnected`. The `ExternalServiceException` is caught by `sync_location` (`:275-293`) and recorded only as location `review_sync_status=FAILED`. The account stays `connected=True` indefinitely. Every worker cycle, every discovery refresh, and every user request keeps sending the dead refresh token to Google.
2. **Automatic disconnect is over-broad where it does fire [CONFIRMED].** `_fetch_page` disconnects on any `ExternalServiceException` from the forced refresh (`:178-179`), including timeouts and 5xx from Google's token endpoint. A transient Google failure can disconnect a healthy account.
3. **No "reauthorization required" state exists.** The only flag is `connected` (`models/gmb_account.py:60`). Several services already treat `connected=False` as "reconnect required" (`gmb_post_schedule_service.py:103`, `gmb_post_series_service.py:113`, `gmb_audit_service.py:75`), and the frontends already render a reconnect CTA for it. That makes it a usable, migration-free signal.

---

## 6. HTTP 400 → 502 error mapping

### 6.1 Trace [FACT]

1. Google returns **400** `{"error":"invalid_grant","error_description":"…"}`.
2. `_request` catches `HTTPStatusError` (`google_client.py:441`) and logs it (`:446`). Because `refresh_access_token` does **not** pass `classify_errors=True`, `_raise_classified` is skipped (`:447-453`). This is a deliberate design choice explained in `_request`'s docstring (`:423-436`).
3. It raises a plain `ExternalServiceException` (`:454-457`).
4. `_refresh` does not catch it (`oauth_service.py:164`). `discover_locations` does not catch it (`location_service.py:299`).
5. The shared handler emits `status_code=502`, `error_code=EXTERNAL_SERVICE_ERROR`, and the exception message (`handlers.py:33-49`).

### 6.2 Assessment

- **Misclassification: CONFIRMED.** `invalid_grant` is a permanent condition for that grant. Retrying cannot succeed; only user reauthorization can. Status 502 tells every consumer the opposite:
  - the web client retries it (§9);
  - the web UI calls it a Sendlo outage;
  - publishing labels the same exception `GOOGLE_UNAVAILABLE` with "it is safe to try again" (`gmb_post_publishing_service.py:352-365`). `GOOGLE_AUTH_FAILED` there is reserved for `GoogleAuthExpiredError` (a 401 from a resource API), which a refresh failure never raises.
- **Diagnostic loss: CONFIRMED [PROBE].** `_log_error` and `_safe_google_error_detail` assume the Business Profile error envelope (`error` as an object). For the OAuth envelope they drop `error_description`. That is Google's human-readable reason and is not secret. Its loss is the main reason hypothesis A cannot be narrowed today.
- **Minor information exposure.** The client-facing message includes the token endpoint URL and the string "unexpected response shape". This is not a secret, but it is internal detail the brief says should not reach users.
- **Status-code caution for the fix.** The web API interceptor treats **401** as "Sendlo session expired" and runs its silent session refresh (`sendlo-frontend/src/lib/gmbReadRetry.ts:12-13`). A Google reauthorization failure must therefore **not** be returned as 401, or it would be confused with the user's own Sendlo login. **409** with a structured `errors[].reason` matches existing GMB conventions (`gmb_audit_service.py:75` returns a 409-class conflict with `ACCOUNT_DISCONNECTED`; the web maps 409 to the server message at `gmbErrors.ts:190-191`).

---

## 7. Account-specific vs. system-wide impact

### 7.1 What the current evidence supports

- The `google_api.error` line carries **no account identifier** (`google_client.py:401-411`), by design for log privacy.
- The paired `app_exception` line carries `path` (`handlers.py:40`). The GMB redactor only rewrites Google resource names (`accounts/…`, `locations/…`, etc.) and tokens (`log_privacy.py:24-50`), **not** Sendlo UUIDs in Sendlo paths. [INFERENCE] The raw production log line therefore most likely contains the Sendlo `gmb_accounts.id` in the path. The `{id}` in the brief looks like a template or redaction by whoever pasted it. This UUID is an internal Sendlo key, not a Google identifier, and is safe to use for scoping.
- `/gmb/accounts` succeeding and posts succeeding gives no information about scope, because neither touches tokens.

[INFERENCE] **System-wide signature:** if the OAuth client were broken (B or C), every account would fail on its next refresh, and every worker would log token-endpoint failures for all accounts with enabled locations. **Single-account signature:** one distinct account UUID in the failing paths, and other accounts' `last_refreshed_at` still advancing.

### 7.2 Read-only queries to establish scope

These queries never select token columns. `IS NULL` on an encrypted column does not decrypt anything. Run them on a read replica or with a read-only role.

```sql
-- 1. Accounts whose stored access token has not been successfully refreshed recently.
--    Review sync refreshes roughly every 30 min for accounts with enabled locations,
--    so a connected account with enabled locations and a stale expiry is very likely failing.
SELECT a.id,
       a.connected,
       a.created_at,
       a.last_refreshed_at,
       a.token_expires_at,
       (a.refresh_token IS NULL) AS has_no_refresh_token,
       count(l.id) FILTER (WHERE l.enabled) AS enabled_locations
FROM gmb.gmb_accounts a
LEFT JOIN gmb.gmb_locations l ON l.gmb_account_id = a.id
GROUP BY a.id
ORDER BY a.token_expires_at NULLS FIRST;

-- 2. Locations whose last review sync failed at the OAuth token endpoint (message text from
--    google_client.py:454-457 via review_sync_service.py:284; contains no secrets).
SELECT l.gmb_account_id, count(*) AS locations, max(l.updated_at) AS latest
FROM gmb.gmb_locations l
WHERE l.last_review_sync_error LIKE '%oauth2.googleapis.com/token%'
GROUP BY l.gmb_account_id;

-- 3. For each affected account: the last successful connect (tests the 7-day Testing-mode signature).
--    oauth_states rows are never purged by gmb-service code.
SELECT s.user_id, max(s.used_at) AS last_connect
FROM gmb.oauth_states s
WHERE s.used_at IS NOT NULL
  AND s.user_id IN (SELECT user_id FROM gmb.gmb_accounts WHERE id IN (/* affected ids */))
GROUP BY s.user_id;
```

On logs: count distinct account UUIDs in `app_exception` lines where `error_code=EXTERNAL_SERVICE_ERROR` and the path matches `/gmb/accounts/*/locations`, and count `google_api.error` lines with `url=…oauth2.googleapis.com/token` per worker container.

---

## 8. Fix feasibility verdict

| Question | Answer |
|---|---|
| Can the affected account(s) be restored? | **Yes, by reauthorization.** `prompt=consent` guarantees a new refresh token (`google_client.py:525-545`). The upsert overwrites the dead token and sets `connected=True` (`gmb_account_repository.py:58-66`). Reconnect by the same owner works whether the row is connected or disconnected (`:51`). No data is lost: locations, posts, and reviews are keyed to `gmb_accounts.id`, which is reused. |
| Is a code change required? | **Yes**, to stop the same dead grant from failing indefinitely, from being misreported as an outage, and from being retried. It is not needed to restore the account. |
| Is a configuration change required? | **Only if** the consent screen is in Testing (B), or the OAuth client changed (C). Neither is confirmed. |
| Can it ship without disconnecting healthy users? | **Yes**, if automatic retirement triggers **only** on a definitive `invalid_grant` from the refresh grant, never on transient token-endpoint failures. Note that the current over-broad disconnect (§5.1 item 2) is itself a risk to healthy users and should be narrowed in the same change. |
| Backend feature freeze | A backend feature freeze is in effect. These are defect fixes with no schema change in the recommended form, but confirm they are permitted under the freeze before implementation. |

---

## 9. Remediation options

### Option 1 — Reauthorization recovery (operational)

- **Necessary:** Yes, for the affected account(s). This is the only way to restore a dead grant.
- **Evidence:** §8.
- **Changes:** None. Identify the account(s) (§7.2) and ask the owner to reconnect from the existing GMB connect flow.
- **Complexity:** LOW. **Regression risk:** none. **Compatibility:** n/a.
- **Tests:** none new. Verify afterwards that `last_refreshed_at` advances and locations returns 200.
- **Rollback:** n/a. **Independent:** yes, and it can happen today.
- **Caveat:** if B is true, the reconnected token dies again in about 7 days. Check B first or alongside.

### Option 2 — Token persistence correction

- **Necessary:** **No.** Already implemented (`gmb_account_repository.py:61-62`) and tested.
- **Action:** add only the disconnect → reconnect regression test in §11.

### Option 3 — OAuth configuration correction

- **Necessary:** **Conditional.** Only if the Cloud Console shows the consent screen in Testing, or deployment history shows a changed `GMB_CLIENT_ID`.
- **Changes:** Google Cloud Console (publishing status / app verification for `business.manage`). No repository change. Optionally document the decided status in `docs/operations/configuration-reference.md`.
- **Complexity:** LOW to configure. Google's verification review may take time and is external.
- **Regression risk:** LOW. **Rollback:** n/a. **Independent:** yes.
- **Note:** moving out of Testing does not revive already-expired tokens. Affected users must still reconnect (Option 1).

### Option 4 — Refresh coordination (locking)

- **Necessary:** **No.** Hypothesis E is ruled out as a cause, since Google does not rotate refresh tokens.
- **Optional later:** a per-account Redis lock would reduce duplicate token-endpoint calls. `redis_client.acquire_idempotency_lock` already exists (`workers/review_sync_worker.py:164-176`). Complexity MEDIUM, with a lock-failure-mode design needed. Not recommended for this incident.

### Option 5 — OAuth error classification (core code fix)

- **Necessary:** **Yes.** Defect F is confirmed.
- **Proposed shape:**
  1. In `refresh_access_token` (`google_client.py:567-580`), on HTTP 400 parse the OAuth envelope. If `error == "invalid_grant"`, raise a new typed `GoogleAuthorizationRevokedError`.
     - **Subclass `ExternalServiceException`**, so every existing `except ExternalServiceException` keeps matching.
     - Set its HTTP mapping to **409** with `errors=[{"code": ..., "reason": "GOOGLE_AUTH_FAILED"}]`. That reason string is already in the web's copy table (`gmbErrors.ts:245`).
     - **Not 401** (§6.2).
     - Every other status or OAuth error keeps today's `ExternalServiceException` (502). That includes `invalid_client`, which signals Sendlo misconfiguration and should stay a server-side failure, not ask the user to reconnect.
  2. Make `_log_error` (and the safe-detail helper) recognise the OAuth envelope: log `error` plus a truncated `error_description`. Never log the request body, because it contains the refresh token and client secret.
  3. In `gmb_post_publishing_service.py:352-365`, map the new type to `GOOGLE_AUTH_FAILED` **before** the generic `ExternalServiceException → GOOGLE_UNAVAILABLE` row.
- **Files:** `gmb-service/app/services/google_client.py`, `gmb-service/app/services/oauth_service.py` (type pass-through only), `gmb-service/app/services/gmb_post_publishing_service.py`, `gmb-service/app/services/location_photo_service.py:74` (already has a `GOOGLE_AUTH_FAILED` mapping; verify it catches the new type).
- **Complexity:** LOW–MEDIUM.
- **Regression risk:** MEDIUM. Every caller in §3.1 sees a new subtype. Subclassing keeps `except` clauses working, but **any caller that lets the exception reach the API layer changes from 502 to 409**. That is intended, but it must be checked per endpoint.
- **Compatibility:** response envelope unchanged; only status and reason differ. The web already handles 409 (`gmbErrors.ts:190-191`). Mobile's `gmb-reply.ts:95` keys on 502/503, so it degrades to the server message.
- **Rollback:** revert the commit. No data changes.
- **Independent:** yes.

### Option 6 — Frontend recovery

- **Necessary:** **Yes** (G confirmed), after Option 5.
- **Changes:**
  - Web: map `errors[].reason === "GOOGLE_AUTH_FAILED"` / `"ACCOUNT_DISCONNECTED"` on the locations query to a reconnect state in `sendlo-frontend/src/components/gmb/locations-panel.tsx`.
  - Web: gate `useGmbLocations` in `sendlo-frontend/src/hooks/gmb/useGmbReviews.ts:66` on `account.connected`, like the other three callers.
  - Mobile: the same mapping in `sendlo-mobile/src/app/gmb/locations.tsx`.
- **Retry:** no change to `gmbReadRetry.ts` is needed. A 409 is already outside `LOCATIONS_TRANSIENT_STATUSES`, so the auto-retry stops by itself once Option 5 ships.
- **Complexity:** LOW. **Regression risk:** LOW.
- **Compatibility:** ship the frontend **before or with** the backend. It is tolerant of both old (502) and new (409) responses.
- **Rollback:** revert. **Independent:** yes.

### Option 7 — Observability

- **Necessary:** **Yes**, minimally.
- **Changes:**
  - Log `gmb_account_id` (Sendlo UUID) on refresh failure at the `_refresh` level, with the OAuth error code and description from Option 5.2.
  - Emit a counter by OAuth error code if `sendlo_shared.metrics` supports it.
  - Alert on token-endpoint failures across **N distinct accounts** within a window. That is the system-wide signature (§7.1) and should page. A single account should not.
- **Complexity:** LOW. **Regression risk:** LOW. Add a log-privacy test (§11).
- **Rollback:** revert. **Independent:** yes.

### Option 8 — Retry controls and automatic retirement of dead grants

- **Necessary:** **Yes.** Defect §5.1 item 1 is confirmed.
- **Changes:**
  1. On `GoogleAuthorizationRevokedError` inside `_refresh`, mark the account `connected=False` (reusing `GmbAccountRepository.disconnect` and `GmbStatusChangedEvent(token_expired=True)` as `review_sync_service.py:92-104` already does). Do **not** call Google's revoke endpoint; the grant is already dead. The write must survive the request's rollback. The API session rolls back on any exception (`database/__init__.py:57-58`), so it needs its own short transaction or a savepoint-then-commit. **This is the subtle part of the fix.**
  2. Narrow `review_sync_service.py:176-180` so it disconnects **only** on the new type, not on every `ExternalServiceException`.
  3. Add the `connected` guard to `discover_locations` (`location_service.py:295-297`), returning 409 `ACCOUNT_DISCONNECTED` before any Google call.
- **Effect:** after one definitive `invalid_grant`, workers skip the account (`review_sync_worker.py:98-100`), scheduled posts and series pause with the existing `ACCOUNT_DISCONNECTED` reason, and the UI shows reconnect. Reconnecting restores `connected=True`.
- **Alternative:** a new `reauth_required` column would distinguish "user disconnected" from "Google revoked". It needs a migration and every reader of `connected` to be reviewed. Not recommended now; `token_expired` on the existing event already carries the distinction.
- **Complexity:** MEDIUM (transaction boundary).
- **Regression risk:** MEDIUM. The main risk is a false disconnect, mitigated by triggering only on `invalid_grant`.
- **Compatibility:** no schema change.
- **Rollback:** revert the code. Accounts already marked disconnected stay disconnected. That is the correct state, since their grants are dead, and they recover by reconnecting. Do **not** bulk-flip them back.
- **Independent:** depends on Option 5's exception type.

---

## 10. Prioritised remediation plan

| Priority | Action | Type | Depends on |
|---|---|---|---|
| **P0** | Run the §7.2 read-only queries and log searches to identify affected account(s) and establish scope | Investigation | Production read access |
| **P0** | Check the GMB OAuth consent screen publishing status and `GMB_CLIENT_ID` change history (IDs only) in Google Cloud Console | Investigation | Console access |
| **P0** | Ask the affected owner(s) to reconnect (Option 1). If Testing mode is confirmed, publish the app first (Option 3). | Operational | Rows above |
| **P1** | Option 5 (classification + `error_description` logging) | Code | Approval |
| **P1** | Option 8 (retire dead grants on `invalid_grant` only; narrow the over-broad disconnect; guard `discover_locations`) | Code | Option 5 |
| **P1** | Option 6 (frontend reconnect state; gate `useGmbReviewSync`) | Code (frontends) | Ship before or with P1 backend |
| **P1** | Option 7 (account-tagged logging, distinct-account alert) | Code + ops | Option 5 |
| **P2** | Remove the client-facing token URL from error messages | Code | Option 5 |
| **P2** | Update the stale docstring in `google_client.py:58-67` ("no live Google Cloud OAuth client") | Docs | — |
| Not recommended | Option 2 (already done), Option 4 (not a cause), new `reauth_required` column | — | — |

---

## 11. Affected files and functions

| File | Function / lines | Change category |
|---|---|---|
| `gmb-service/app/services/google_client.py` | `refresh_access_token` 567-580, `_request` 413-475, `_log_error` 395-411, `_safe_google_error_detail` 105-124 | Option 5, 7 |
| `gmb-service/app/services/oauth_service.py` | `_refresh` 153-176 | Option 7, 8 |
| `gmb-service/app/services/location_service.py` | `discover_locations` 286-358 | Option 8 (connected guard) |
| `gmb-service/app/services/review_sync_service.py` | `_fetch_page` 156-186, `_mark_account_disconnected` 92-104 | Option 8 |
| `gmb-service/app/services/gmb_post_publishing_service.py` | `_GOOGLE_FAILURES` 352-365 | Option 5 |
| `gmb-service/app/services/location_photo_service.py` | reason map near line 74 | Option 5 (verify) |
| `gmb-service/app/repositories/gmb_account_repository.py` | `disconnect` 93-95 | Reused, unchanged |
| `sendlo-frontend/src/hooks/gmb/useGmbReviews.ts` | `useGmbReviewSync` 64-66 | Option 6 |
| `sendlo-frontend/src/components/gmb/locations-panel.tsx` | locations query error state | Option 6 |
| `sendlo-frontend/src/lib/gmbErrors.ts` | 205-211, 242-245 | Option 6 (reuse reason copy) |
| `sendlo-mobile/src/app/gmb/locations.tsx` | error state | Option 6 |

---

## 12. Regression and integration test plan

Existing fixtures make most of these local: `tests/fake_google_client.py` (has `refresh_should_fail`), `respx`-mocked HTTP for client-level tests (pattern in `tests/test_google_client_*.py`), and the `db_session` fixture in `tests/conftest.py`. The phased-delivery rule applies: every changed public endpoint needs an integration test.

### 12.1 Runnable locally (unit/integration, mocked Google, local Postgres/Redis)

| # | Test | Layer |
|---|---|---|
| 1 | Connect → callback persists encrypted access and refresh tokens; `connected=True` (exists: `test_connect_then_callback_persists_account`) | service |
| 2 | Reconnect without a new refresh token keeps the old one (exists) | service |
| 3 | **New:** disconnect (revoke) → reconnect with a new refresh token replaces the old one and sets `connected=True` | service |
| 4 | Proactive refresh success updates `access_token`, `token_expires_at`, `last_refreshed_at`; `refresh_token` unchanged (exists in part) | service |
| 5 | **New:** `refresh_access_token` with respx 400 `{"error":"invalid_grant","error_description":"Token has been expired or revoked."}` raises `GoogleAuthorizationRevokedError` | client |
| 6 | **New:** 400/401 `invalid_client` and `unauthorized_client` stay generic `ExternalServiceException` (502), are **not** reauth, and do **not** disconnect | client + service |
| 7 | **New:** token endpoint 500/503/timeout → generic 502; account **not** disconnected | client + service |
| 8 | **New:** `GET /gmb/accounts/{id}/locations` with an expired access token + `invalid_grant` → **409**, `errors[0].reason == "GOOGLE_AUTH_FAILED"`, account `connected=False` **after commit** (the rollback trap) | API integration |
| 9 | **New:** second call to the same endpoint → 409 `ACCOUNT_DISCONNECTED` with **zero** calls to the token endpoint | API integration |
| 10 | **New:** a disconnected account's locations call makes zero Google calls | API integration |
| 11 | **New:** review sync, proactive-refresh `invalid_grant` → account disconnected, location `FAILED`, `GmbStatusChangedEvent(token_expired=True)` published once | worker/service |
| 12 | **New:** review sync, forced-refresh transient 503 → account stays connected (regression for the over-broad disconnect) | worker/service |
| 13 | **New:** two concurrent requests for the same account both hit `invalid_grant` → account ends disconnected, no exception other than 409, no deadlock | service (asyncio.gather) |
| 14 | **New:** DB failure while marking disconnected (simulated flush error) → response is still a classified error, not a 500 leaking internals | service |
| 15 | **New:** healthy account B unaffected while account A is `invalid_grant`: B's discovery returns 200 and B stays connected | API integration |
| 16 | **New:** log privacy. Capture logs across 5–8 and assert there is no refresh token, access token, `client_secret`, or `Bearer` value; assert `error_description` and the `gmb_account_id` UUID **are** present (extend `tests/test_gmb_log_privacy.py`) | logging |
| 17 | **New:** publishing `_GOOGLE_FAILURES` maps the new type to `GOOGLE_AUTH_FAILED`, not `GOOGLE_UNAVAILABLE` | service |
| 18 | Full existing GMB suite: accounts, locations, posts, schedules, series, replies, reviews, photos, audits | regression |
| 19 | Web: `gmbReadRetry` does not retry 409; locations panel renders reconnect for `GOOGLE_AUTH_FAILED`; `useGmbReviewSync` does not fetch for disconnected accounts (`hooks/gmb/__tests__/retry-policy.test.ts` already constrains retry policies) | frontend unit |
| 20 | Mobile: locations screen renders reconnect for 409 + reason | frontend unit |

### 12.2 Controlled staging only (real Google, a test Google account, never a customer account)

| # | Test |
|---|---|
| S1 | Real connect → locations 200 → revoke Sendlo's access at myaccount.google.com → wait for access-token expiry (or force the expiry timestamp in the **staging** DB) → locations returns 409 reconnect; logs show the real `error_description` |
| S2 | Reconnect after S1 → locations 200; workers resume |
| S3 | Sendlo-initiated disconnect → reconnect → 200 |
| S4 | Confirm the staging OAuth client's publishing status matches production's assumptions |

---

## 13. Deployment, monitoring and rollback

**Order:**

1. P0 investigation and reconnect (no deploy).
2. Frontend (web, then mobile) with the tolerant error mapping.
3. Backend Options 5 + 7.
4. Backend Option 8.

Options 5/7 and 8 can be separate releases, so that the classification change can be watched before automatic disconnection is enabled.

**Pre-deploy:** run the §7.2 queries to record a baseline (count of connected accounts and of accounts with stale `token_expires_at`).

**Monitor for 48 h after each step:**

- 409 `GOOGLE_AUTH_FAILED` rate by distinct account;
- 502 rate on `/gmb/accounts/*/locations` (should drop to ~0);
- count of `connected=False` transitions with `token_expired=True` (should match the baseline stale-account count, **not** exceed it);
- token-endpoint calls per account per hour (should drop for retired accounts).

**Abort trigger:** disconnect transitions noticeably above the baseline count of stale accounts suggests a false-positive classification. Roll back the Option 8 release.

**Rollback:** revert the commit. No migration is involved. Accounts already marked disconnected stay disconnected and recover by reconnecting. Do not mass-update `connected` back to `true`: their grants are dead and would immediately resume failing.

---

## 14. Security and data-loss risks

| Risk | Assessment |
|---|---|
| Losing integrations or data | None in the recommended design. No rows are deleted, `gmb_accounts.id` is preserved across reconnect, and all child data stays linked. |
| False disconnection of healthy accounts | **Present today** (`review_sync_service.py:178-179` disconnects on transient errors). The fix narrows it. The main residual risk of the fix is misclassification, mitigated by tests 6, 7, 12 and the abort trigger. |
| Secrets in logs | The current code redacts tokens in URLs and Bearer headers (`google_client.py:87-99`, `log_privacy.py:24-50`). The refresh request **body** (refresh token, client secret) is never logged today, and the fix must keep it that way (test 16). `error_description` is Google-authored and contains no credentials. |
| Internal detail in client responses | Today's 502 message exposes the token endpoint URL. Low severity; fixed at P2. |
| `TOKEN_ENCRYPTION_KEY` default | **Separate finding.** The settings default is a public, dev-only Fernet key (`config.py:93-96`), with no validator forcing an override outside development. If production relied on the default, encrypted tokens would be readable by anyone with a DB dump. Production values were not inspected. Verify that the key is set (presence only). Not the cause of this incident: a key mismatch produces decryption errors, not `invalid_grant`. |
| Disconnect leaves encrypted tokens at rest | `disconnect` sets `connected=False` but keeps both encrypted tokens. Low risk, since they are revoked or dead, but consider nulling `access_token` on retirement in a later change. |
| Shared OAuth client with auth-service | auth-service uses separate `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` variables (`auth-service/app/core/config.py:75-76`) and does not request offline access or revoke. Whether production points both at the same Google client is **unknown**. If it does, revoking via GMB disconnect could affect the combined grant (`include_granted_scopes=true`). Verify client IDs (not secrets). |

---

## 15. Missing evidence and next investigation steps

Ordered by information value. All steps are read-only.

1. **Production log lines** around the incident: the full `app_exception` line (account UUID in `path`), `X-Request-ID`, timestamps, and container name for each `google_api.error` with the token URL. This establishes scope (H) and whether workers fail for the same account(s).
2. **The §7.2 DB queries** (no token columns): `connected`, `last_refreshed_at`, `token_expires_at`, `has_no_refresh_token`, enabled locations, `last_review_sync_error`, and last connect from `oauth_states`.
   - If the failing account has `connected=false`, **A2 is confirmed**: a disconnected, revoked grant reached via the ungated discovery path.
   - If the failure started about 7 days after the last connect, **B is strongly indicated**.
3. **Google Cloud Console** for the GMB OAuth client: consent-screen user type and **publishing status**, and whether `business.manage` triggered a verification requirement.
4. **Deployment history of `GMB_CLIENT_ID`**: identifier comparison only. A change after the account's last connect indicates C.
5. **The affected owner**: did they remove Sendlo from their Google Account's third-party access page, or click Disconnect in Sendlo, around the start date?
6. **Google's `error_description`**: unavailable from current logs by construction. It becomes available once Option 5.2 ships, or can be captured once in staging (S1).

---

## 16. Acceptance criteria

The remediation is complete when all of the following hold:

1. The affected account(s) are identified, and the cause is classified as A1, A2, A3, B, or C, with evidence recorded in this document.
2. If B is confirmed: the consent screen is out of Testing, and no reconnected account fails again after day 7.
3. Every affected account has reconnected, with `GET /gmb/accounts/{id}/locations` returning 200 and `last_refreshed_at` advancing.
4. A Google `invalid_grant` on the refresh grant returns **409** with `errors[].reason = "GOOGLE_AUTH_FAILED"`, never 502, from the locations endpoint and every live-Google endpoint in §3.1.
5. After the first `invalid_grant`, the account is `connected=False`. No further token-endpoint calls are made for it by the API or any worker until it reconnects.
6. Transient token-endpoint failures (5xx, timeout) and `invalid_client` never disconnect an account.
7. Web and mobile show a reconnect prompt, not "Sendlo is temporarily unavailable", and do not auto-retry the reauth error.
8. Logs for a refresh failure include the Sendlo `gmb_account_id`, the OAuth error code, and Google's `error_description`, and contain no tokens, client secret, or Bearer value (enforced by test).
9. All tests in §12.1 pass, and the full existing GMB suite passes.
10. An alert fires when token-endpoint failures span ≥ N distinct accounts within the agreed window.

---

## 17. Files inspected and tests run

### 17.1 Files inspected

**gmb-service:**

- `app/core/google_client.py`
- `app/services/google_client.py` (1–690 in full; remainder by index)
- `app/services/oauth_service.py`
- `app/api/v1/oauth.py`
- `app/api/v1/locations.py`
- `app/api/v1/posts.py` (list route)
- `app/services/location_service.py` (255–360 and index)
- `app/services/review_sync_service.py` (60–320)
- `app/workers/review_sync_worker.py` (60–240)
- `app/services/gmb_post_publishing_service.py` (325–375, 1055–1090)
- `app/models/gmb_account.py`
- `app/models/oauth_state.py`
- `app/repositories/gmb_account_repository.py`
- `app/schemas/oauth.py`
- `app/core/config.py` (1–125 and validators index)
- `app/core/log_privacy.py`
- `app/db/session.py`
- `.env.example` (variable names only)
- `.env` (presence of variable names only; file is empty)
- `tests/test_oauth_service.py`, `tests/test_oauth_api.py`, `tests/test_locations_api.py`, `tests/test_location_service.py` (test names)
- `tests/fake_google_client.py` (refresh stub)
- `tests/conftest.py` (DB setup)
- grep across `app/` for every `get_valid_access_token`, `force_refresh_access_token`, and `connected` usage

**shared-lib:** `sendlo_shared/exceptions/__init__.py`, `sendlo_shared/exceptions/handlers.py`, `sendlo_shared/database/__init__.py`, `sendlo_shared/security/encryption.py`, `sendlo_shared/models/base.py`.

**Other backend:** `docker-compose.yml` (gmb services, `env_file`), `docs/operations/runbook.md`, `auth-service/app/core/config.py` (Google client variable names), and a grep of `docs/` for consent-screen and token documentation (none found for GMB).

**sendlo-frontend:** `src/api/gmb.ts`, `src/hooks/gmb/useGmbLocations.ts`, `src/hooks/gmb/useGmbReviews.ts`, `src/lib/gmbReadRetry.ts`, `src/lib/gmbErrors.ts`, `src/providers/QueryProvider.tsx`, `src/components/gmb/locations-panel.tsx` / `audit-panel.tsx` / `use-active-gmb-location.ts` (call sites).

**sendlo-mobile:** `src/hooks/use-gmb.ts`, `src/app/gmb/locations.tsx`, `src/lib/gmb-reply.ts`, `src/lib/gmb-post.ts` (502 handling).

### 17.2 Tests run

| Test | Result |
|---|---|
| DB-free, network-free probe: Google's token-endpoint 400 `invalid_grant` body through the real `GoogleBusinessProfileClient._log_error` and `_safe_google_error_detail` (script in the session scratchpad, run with `automation-service/.venv_test` Python) | Reproduced the incident log shape exactly; confirmed `error_description` is dropped (§2.2) |
| gmb-service pytest suite | **Not run.** It requires Postgres and Redis via `settings.database_url`. The local `gmb-service/.env` is empty, so the target database could not be confirmed as a safe local instance, and no gmb-service virtualenv exists on this machine. |
| Frontend test suites | Not run (outside audit scope; read-only inspection only) |

No production systems, databases, credentials, Google accounts, or OAuth flows were accessed or triggered.

---

## Final verdict

### **FIXABLE — ROOT CAUSE NOT YET CONFIRMED**

| | |
|---|---|
| **Confidence** | **MEDIUM.** HIGH that Google is rejecting a stored refresh token and that the handling defects (§5.1, §6.2, G) are real. LOW on *why* the token was invalidated. |
| **Code change required?** | **Yes**: Options 5, 8, 6, 7 (classification, retirement of dead grants, frontend reconnect state, observability). Not needed to restore the affected account. |
| **User reauthorization required?** | **Yes**, for every account whose refresh token Google rejects. No code change can revive a dead grant. |
| **Production configuration change required?** | **Possibly.** Only if the consent screen is in Testing, or `GMB_CLIENT_ID` changed after the token was issued. Neither is confirmed. |
| **Safest next action** | Run the §7.2 read-only queries and pull the full `app_exception` log lines to identify the affected account UUID(s) and their `connected` / `last_refreshed_at` / last-connect values. In parallel, check the OAuth consent screen's publishing status in Google Cloud Console. Then ask the affected owner(s) to reconnect. |
| **Evidence needed before implementation** | (1) Affected account count and IDs from logs and DB. (2) `connected` value of each affected account (confirms or rules out A2). (3) Consent-screen publishing status (B). (4) `GMB_CLIENT_ID` change history, IDs only (C). (5) Confirmation that these defect fixes are permitted under the current backend feature freeze. |
