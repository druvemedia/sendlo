# GMB OAuth `invalid_grant`: Production Impact and Evidence Plan

| | |
|---|---|
| **Follows** | [`GMB_OAUTH_INVALID_GRANT_AUDIT.md`](GMB_OAUTH_INVALID_GRANT_AUDIT.md) (the "first audit") |
| **Date** | 2026-11-03 |
| **Mode** | Read-only. No code, configuration, test, migration, deployment, or data changes. No OAuth grants revoked, no accounts reconnected. |
| **Production access** | **None established.** Every production step below is written for an **authorized operator** to run. |
| **Audience** | Sendlo backend/SRE operator with production shell and database access, and the engineer reviewing the results |

Labels used throughout:

- **[FACT]** — verified in repository code or migrations, with path and line.
- **[PROBE]** — reproduced locally with real repository functions and synthetic input (no network, no database).
- **[EXTERNAL]** — Google's documented behaviour, not verifiable from the repository.
- **[HYPOTHESIS]** — unproven.

Paths are relative to `backend/`.

> **Local environment note.** A Docker stack with production-style container names (`sendlo-gmb-service`, `sendlo-nginx`, …) was running on the audit machine. It had restarted minutes earlier, with an unrelated `phototest-*` stack active alongside. It could not be established whether that stack holds real customer data, so **its database and logs were deliberately not accessed**. If it is a disposable dev stack, an operator may use it to dry-run the SQL in §5. Results from it say nothing about production.

---

## 1. Executive summary

**Root cause status: NOT CONFIRMED.**

- **Established:** Google's token endpoint rejects at least one stored refresh token with `invalid_grant`, and `gmb-service` turns that into a repeating 502 (first audit §3, §6).
- **Unknown:** *why* the token was invalidated, *how many* accounts are affected, and *whether* the affected accounts are still marked connected.

**Correction to the first audit.** Its §7.1 inferred that the `app_exception` log line's `path` would still contain the Sendlo account UUID. **That is wrong** [PROBE, §2.1]. gmb-service's log redactor rewrites `/gmb/accounts/<uuid>/locations` to `/gmb/accounts/<id>/locations`. Separately, `user_id` is never populated in HTTP log context [FACT]. **gmb-service's own logs cannot identify the affected account for this endpoint.** The nginx access log is not redacted and *does* contain the UUID. It is the primary source for correlating logs to accounts (§6).

**New evidence technique.** Each encrypted token column is a Fernet token, which begins with an **unencrypted 8-byte timestamp** recording when it was written. That timestamp can be read in plain SQL **without the encryption key and without exposing the token** [PROBE, §2.2]. The only writer of `refresh_token` is the OAuth callback [FACT], so this gives the exact time each account's current refresh token was issued. Two tests follow:

- the 7-day Testing-mode hypothesis can be **ruled out or strongly indicated** from the database alone (§5, Q5);
- a future reconnect can be verified end to end without ever touching a token value (§8).

**Recommended next action:** an authorized operator runs §6.1 (nginx account UUIDs) and §5 (SQL, Q0–Q6) for the incident window, plus §7's configuration fingerprints. The outcome then selects a branch in §9. No fix should start until one branch is matched.

---

## 2. Confirmed facts

### 2.1 Logging and correlation

| # | Fact | Source |
|---|---|---|
| F1 | gmb-service log lines pass through `redact_google`, which rewrites any `accounts/…`, `locations/…` etc. segment, **including Sendlo's own route paths**. | `gmb-service/app/core/log_privacy.py:24-25,44-50` [FACT]. [PROBE]: `/api/v1/gmb/accounts/3f2a…/locations` → `/api/v1/gmb/accounts/<id>/locations`. |
| F2 | UUIDs passed as named fields (`"gmb_account_id": "…"`) are **not** redacted. | [PROBE] same run |
| F3 | Log JSON fields: `timestamp level service name message request_id user_id` plus `extra` fields. | `shared-lib/sendlo_shared/logging/__init__.py:51-54` |
| F4 | `request_id` is set per HTTP request (from `X-Request-ID` or a new UUID). **`user_id` is never set for HTTP requests.** The only `set_request_context` calls pass `request_id`. | `shared-lib/sendlo_shared/middleware/__init__.py:20-21`; `shared-lib/sendlo_shared/event_bus/consumer.py:92` |
| F5 | Each request emits `http.request` with `path` (redacted per F1), `method`, `status_code`, `latency_ms`, and the request's `request_id`. `google_api.error` and `app_exception` from the same request share that `request_id`. | `middleware/__init__.py:28-35`; `handlers.py:35-41` |
| F6 | The refresh path logs **no** account identifier (`google_api.error` has status/code/message/url only). | `gmb-service/app/services/google_client.py:395-411` |
| F7 | nginx logs `/api/v1/gmb` requests (no `access_log off` there) with the **unredacted** request line, timestamp, status and `rt=`. The format does **not** include `X-Request-ID`. It also includes client IP, referer and user-agent, which are personal data. | `infra/nginx/nginx.conf:30-37`; `infra/nginx/conf.d/sendlo.conf:311-313` (no override); `access_log off` only at `:128,:560` (`/nginx-health`) |
| F8 | nginx writes to `/var/log/nginx` on the named volume `nginx-logs` (container `sendlo-nginx`). | `docker-compose.yml:594-613` |
| F9 | GMB containers use Docker `json-file` logs with **20 MB × 5 files** of rotation each. **Older incident logs may already be gone; capture promptly.** | `docker-compose.yml:14-20` |
| F10 | Worker events that **do** carry account or location IDs: `gmb_discovery_refresh.failed` (`gmb_account_id`, `error_type`), `gmb_account.disconnected_token_refresh_failed` (`gmb_account_id`), `gmb_review_sync.token_rejected_forcing_refresh` (`gmb_account_id`), `gmb_review_sync.location_failed` (`gmb_location_id`, `error`), `location_service.profile_sync_failed` (`gmb_location_id`, `error_type`). The callback logs `gmb_account.connected` (`user_id`, `gmb_account_id`). | `workers/review_sync_worker.py:209-212`; `services/review_sync_service.py:102-104,172-174,285-293`; `services/location_service.py:452-455`; `services/oauth_service.py:99-102` |

### 2.2 Data model and token persistence

| # | Fact | Source |
|---|---|---|
| F11 | Schema `gmb`, database `sendlo`, role `sendlo`. The `sendlo` role owns the database; **no read-only role exists**. | `infra/postgres/init-schemas.sql:15`; `docker-compose.yml:55-62`; `gmb-service/.env.example:5-6` (URL shape only); no `CREATE ROLE`/`GRANT` anywhere under `infra/postgres` |
| F12 | `gmb.gmb_accounts` columns: `id, user_id, google_user_id, email, access_token, refresh_token, token_expires_at, scope, last_refreshed_at, connected, created_at, updated_at`. Created in the init migration; **no later migration alters it**. | `gmb-service/alembic/versions/0081fdd5e141_init.py:26-45`; grep of `alembic/versions` |
| F13 | `gmb.gmb_locations` columns used here: `id, gmb_account_id, enabled, google_location_resource` (nullable after content expiry), `last_synced_at, last_review_sync_at, next_review_sync_at, review_sync_status` (`PENDING/OK/PARTIAL/FAILED`), `last_review_sync_error` (≤1000), `last_profile_synced_at, profile_sync_status, profile_sync_error` (≤1000). | `0081fdd5e141_init.py:64-80`; `b92c19f32044_review_sync.py:29-39`; `9be8d23cf9a1_gmb_profile_sync.py:37-46`; `models/gmb_location.py:118-276`; `models/enums.py:55-69` |
| F14 | `gmb.oauth_states`: `id, user_id, state, expires_at, used_at, platform, created_at, updated_at`. `used_at` is set **before** the code exchange, so it marks callback *attempts*, successful or not. No code purges these rows. | `0081fdd5e141_init.py:47-62`; `services/oauth_service.py:63-68` |
| F15 | `refresh_token` is written in exactly one place: the OAuth callback upsert, and only when Google returned a new one. `access_token` is written at callback and on every refresh. No key rotation or re-encryption code exists. | `repositories/gmb_account_repository.py:60-62`; `services/oauth_service.py:171`; grep for `MultiFernet`/`rotate` (none) |
| F16 | Both token columns are Fernet ciphertext. Fernet's first 9 bytes (version `0x80` + 64-bit big-endian Unix time) are unencrypted. In SQL, `decode(translate(left(col,12),'-_','+/'),'base64')` yields exactly those 9 bytes. | `shared-lib/sendlo_shared/security/encryption.py:42-50`. [PROBE]: throwaway-key Fernet token decoded with these exact steps → version `0x80`, timestamp delta **0 s**. |
| F17 | `last_review_sync_error` / `profile_sync_error` hold `str(exc)` for refresh failures. For a token-endpoint 400 that string is `Google API request to https://oauth2.googleapis.com/token failed (status=400): unexpected response shape`. For a missing token it is `Google access token expired and no refresh_token is stored for this account`. `last_review_sync_at` only advances on non-FAILED syncs. | `services/review_sync_service.py:275-284,314-320`; `services/location_service.py:450-456`; `services/google_client.py:454-457`; `services/oauth_service.py:159-162`; first audit §2.2 [PROBE] |
| F18 | Review sync visits locations that are enabled, have `google_location_resource`, belong to a **connected** account, and are due; the default interval is 1800 s. Each visit proactively refreshes an access token within 300 s of expiry. | `repositories/gmb_location_repository.py:150-165`; `core/config.py:198`, `:104-106` |
| F19 | Settings come from container environment variables. `.env` files are excluded from images. | `.dockerignore` (`**/.env`); `docker-compose.yml:226-229` (`env_file`) |

### 2.3 Behaviour carried over from the first audit (re-verified)

- **F20.** A proactive-refresh failure never marks an account disconnected (`review_sync_service.py:164`, outside the `try` at `:165-180`).
- **F21.** `discover_locations` does not check `connected` (`location_service.py:295-299`).
- **F22.** `disconnect` revokes the token and sets `connected=false` (`oauth_service.py:108-122`).

---

## 3. Unknowns and hypotheses

| ID | Hypothesis | Status | Decided by |
|---|---|---|---|
| H-scope | One account vs. several vs. all | UNKNOWN | §6.1 distinct UUIDs with 502; §5 Q2/Q3 |
| H-connected | Affected accounts are still `connected=true` | UNKNOWN. LIKELY if the token died while connected, because of F20. | §5 Q2 `classification` |
| A1 | Owner revoked Sendlo in their Google Account | POSSIBLE | Owner confirmation; Q5 shows a non-7-day death |
| A2 | Account was disconnected in Sendlo (grant revoked) and the locations endpoint was still called | POSSIBLE | Affected UUID has `connected=false` (Q2) **and** appears in nginx 502s after `updated_at` |
| A3 | Inactivity or per-user token-count limits | UNLIKELY | Q2 `oauth_callbacks` count; refresh activity |
| B | Consent screen External + **Testing**, so refresh tokens expire 7 days after issue [EXTERNAL] | UNKNOWN | **Q5** (decisive rule-out test); Console (§7.1) |
| C | `GMB_CLIENT_ID`/secret switched to a different OAuth client after tokens were issued | POSSIBLE (low) | Q6 cutover pattern; §7.2 fingerprints across containers and over time |
| K | Production `TOKEN_ENCRYPTION_KEY` is the public default | UNKNOWN. **Not a cause of this symptom**: a wrong key fails decryption (500), not `invalid_grant`. Security concern only. | §7.3 |
| D/E | Persistence bug or concurrency as cause | RULED OUT in the first audit (§4); unchanged | — |

---

## 4. Read-only safety controls for the SQL

Because the only role is the database owner (F11), read-only behaviour must be enforced by the session. Apply **all** of these:

1. **Prefer a replica or a restored snapshot** if the operator has one. None is defined in this repository.
2. **Force read-only at connect time** with `PGOPTIONS='-c default_transaction_read_only=on'`. Every transaction in the session is then read-only unless explicitly overridden; the script never overrides it.
3. **Wrap the script** in `BEGIN … READ ONLY` and end it with `ROLLBACK`.
4. **Abort if not read-only**, using the `DO` guard in Q0, and run with `ON_ERROR_STOP=1`.
5. **Bound impact** with `statement_timeout=15s` and `lock_timeout=2s`. Plain `SELECT`s take no conflicting locks.
6. **Never select** `access_token`, `refresh_token`, `google_user_id`, `email` or `scope` values. The queries read token columns only via `IS NULL`, the Fernet timestamp header, or (Q7 only) an `md5` of the **ciphertext**. None of these reveal the token.
7. Review the script text before running it. The `sendlo` role *could* re-enable writes with an explicit `SET`; the script contains no such statement.

Operator command (production host, inside the compose project):

```bash
docker exec -i \
  -e PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=15s -c lock_timeout=2s' \
  sendlo-postgres \
  psql -U sendlo -d sendlo -X -v ON_ERROR_STOP=1 -P pager=off \
  -f - < gmb_impact_readonly.sql > gmb_impact_results.txt
```

`gmb_impact_readonly.sql` is the concatenation of Q0–Q6 below, between the `BEGIN` and `ROLLBACK` shown in Q0.

---

## 5. Read-only SQL queries

Table and column names were verified against the migrations and models (F11–F14). **The SQL has not been executed against any database** in this audit (no access). The Fernet-header expression's logic was validated in Python (F16). Run Q0 first: it confirms the live schema matches before anything else runs.

### Q0. Session guard and schema verification

```sql
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;

DO $$
BEGIN
  IF current_setting('transaction_read_only') <> 'on' THEN
    RAISE EXCEPTION 'ABORT: session is not read-only';
  END IF;
END $$;

SELECT current_user, current_database(), now() AS db_now,
       current_setting('transaction_read_only') AS read_only;

-- Must list all four, with schema gmb.
SELECT table_schema, table_name
FROM information_schema.tables
WHERE table_schema = 'gmb'
  AND table_name IN ('gmb_accounts', 'gmb_locations', 'oauth_states', 'alembic_version')
ORDER BY table_name;

-- Names only. Must match F12.
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_schema = 'gmb' AND table_name = 'gmb_accounts'
ORDER BY ordinal_position;

SELECT version_num FROM gmb.alembic_version;
```

### Q1. How many connections exist, connected vs. disconnected

```sql
SELECT count(*)                                                        AS total_accounts,
       count(*) FILTER (WHERE connected)                               AS connected,
       count(*) FILTER (WHERE NOT connected)                           AS disconnected,
       count(*) FILTER (WHERE refresh_token IS NULL)                   AS without_refresh_token,
       count(*) FILTER (WHERE connected AND token_expires_at < now())  AS connected_access_token_expired
FROM gmb.gmb_accounts;
```

### Q2. Per-account health (no secrets, no Google identifiers)

`refresh_token_written_at` is when the account's current refresh token was issued (F15, F16). `access_token_written_at` is the last successful connect or refresh.

```sql
WITH acct AS (
  SELECT a.id, a.user_id, a.connected, a.created_at, a.updated_at,
         a.last_refreshed_at, a.token_expires_at,
         (a.refresh_token IS NULL) AS no_refresh_token,
         CASE WHEN a.refresh_token IS NOT NULL THEN to_timestamp(
           ('x' || encode(substring(decode(translate(left(a.refresh_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint)
         END AS refresh_token_written_at,
         to_timestamp(
           ('x' || encode(substring(decode(translate(left(a.access_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint)
           AS access_token_written_at
  FROM gmb.gmb_accounts a
),
loc AS (
  SELECT l.gmb_account_id,
         count(*)                                   AS locations,
         count(*) FILTER (WHERE l.enabled)          AS enabled_locations,
         count(*) FILTER (WHERE l.last_review_sync_error LIKE '%/token failed (status=400)%'
                             OR l.profile_sync_error     LIKE '%/token failed (status=400)%') AS locations_token_400,
         count(*) FILTER (WHERE l.last_review_sync_error LIKE '%no refresh_token is stored%'
                             OR l.profile_sync_error     LIKE '%no refresh_token is stored%') AS locations_no_rt_error,
         max(l.last_review_sync_at)                 AS last_good_review_sync_at
  FROM gmb.gmb_locations l
  GROUP BY l.gmb_account_id
),
cb AS (
  SELECT s.user_id,
         max(s.used_at)                             AS last_callback_attempt_at,
         count(*) FILTER (WHERE s.used_at IS NOT NULL) AS callback_attempts
  FROM gmb.oauth_states s
  GROUP BY s.user_id
)
SELECT acct.id AS gmb_account_id,
       acct.user_id,
       acct.connected,
       acct.created_at,
       acct.updated_at,
       acct.last_refreshed_at,
       acct.token_expires_at,
       acct.no_refresh_token,
       acct.refresh_token_written_at,
       acct.access_token_written_at,
       round((extract(epoch FROM now() - acct.refresh_token_written_at) / 86400)::numeric, 2)                    AS rt_age_days_now,
       round((extract(epoch FROM acct.last_refreshed_at - acct.refresh_token_written_at) / 86400)::numeric, 2)   AS rt_age_days_at_last_good_refresh,
       coalesce(loc.locations, 0)          AS locations,
       coalesce(loc.enabled_locations, 0)  AS enabled_locations,
       coalesce(loc.locations_token_400, 0) AS locations_token_400,
       coalesce(loc.locations_no_rt_error, 0) AS locations_no_rt_error,
       loc.last_good_review_sync_at,
       cb.last_callback_attempt_at,       -- per user, not per account; a user may own several accounts
       cb.callback_attempts,
       CASE
         WHEN NOT acct.connected                                   THEN 'DISCONNECTED'
         WHEN coalesce(loc.locations_token_400, 0) > 0             THEN 'CONNECTED_TOKEN_REJECTED'
         WHEN acct.no_refresh_token                                THEN 'CONNECTED_NO_REFRESH_TOKEN'
         WHEN coalesce(loc.enabled_locations, 0) > 0
              AND acct.token_expires_at < now() - interval '3 hours' THEN 'CONNECTED_STALE_SUSPECT'
         WHEN acct.token_expires_at >= now() - interval '3 hours'  THEN 'CONNECTED_REFRESHING'
         ELSE 'CONNECTED_IDLE_UNKNOWN'
       END AS classification
FROM acct
LEFT JOIN loc ON loc.gmb_account_id = acct.id
LEFT JOIN cb  ON cb.user_id = acct.user_id
ORDER BY classification, acct.token_expires_at NULLS FIRST;
```

How to read the classifications:

- **`CONNECTED_TOKEN_REJECTED`**: a worker last saw a token-endpoint 400 for this account, and Sendlo still marks it connected. This is H-connected confirmed for that account.
- **`CONNECTED_STALE_SUSPECT`**: the account has enabled locations, so review sync (every ~30 min, F18) should keep `token_expires_at` near `now()`. A token more than 3 hours stale means refresh is failing even without a recorded error. The 3-hour margin is roughly one access-token lifetime plus the sync interval plus jitter.
- **`CONNECTED_IDLE_UNKNOWN`**: no enabled locations, so nothing refreshes in the background, and this query cannot tell. Use nginx (§6.1).
- **`DISCONNECTED`**: if one of these UUIDs appears in nginx 502s for `/locations`, that is the A2 pattern.

### Q3. Scope summary

Run Q2 as a temporary view if preferred; this is the same CTE with an aggregate.

```sql
-- Replace the final SELECT of Q2 with:
SELECT classification, count(*) AS accounts,
       min(refresh_token_written_at) AS oldest_rt, max(refresh_token_written_at) AS newest_rt
FROM ( /* Q2 final SELECT, unchanged */ ) q
GROUP BY classification
ORDER BY classification;
```

### Q4. Location-level detail for suspect accounts

Error text is already Google-ID-redacted at write time (F17).

```sql
SELECT l.gmb_account_id, l.id AS gmb_location_id, l.enabled,
       (l.google_location_resource IS NULL) AS identifier_expired,
       l.review_sync_status, l.last_review_sync_at, l.next_review_sync_at,
       left(l.last_review_sync_error, 160) AS review_sync_error,
       l.profile_sync_status, l.last_profile_synced_at,
       left(l.profile_sync_error, 160) AS profile_sync_error,
       l.updated_at
FROM gmb.gmb_locations l
WHERE l.last_review_sync_error LIKE '%/token%'
   OR l.profile_sync_error     LIKE '%/token%'
   OR l.last_review_sync_error LIKE '%refresh_token%'
   OR l.profile_sync_error     LIKE '%refresh_token%'
ORDER BY l.gmb_account_id, l.updated_at DESC;
```

### Q5. Decisive test for hypothesis B (Testing-mode 7-day expiry)

[EXTERNAL] In Testing status, a refresh token stops working 7 days after it is issued. So **any** account whose refresh token was still being used successfully more than 7 days after issue proves the 7-day limit was not in effect for that client during that period.

```sql
-- (a) Falsification: count > 0  ⇒  B RULED OUT (for the client those tokens belong to).
SELECT count(*) AS accounts_refreshed_successfully_after_rt_age_7d
FROM gmb.gmb_accounts a
CROSS JOIN LATERAL (SELECT to_timestamp(
  ('x' || encode(substring(decode(translate(left(a.refresh_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint) AS rt_at) t
WHERE a.refresh_token IS NOT NULL
  AND a.last_refreshed_at > t.rt_at + interval '7 days';

-- (b) Signature: B is strongly indicated if (a) = 0 AND every rejected/stale account shows
--     rt_age_days_at_last_good_refresh < 7 and rt_age_days_now >= 7 (read from Q2).
```

**Caveat for (a):** `last_refreshed_at` is also set at connect time, but a connect always rewrites `refresh_token` in the same transaction (F15). So `last_refreshed_at > rt_at + 7 days` can only come from a genuine refresh made with that same token.

### Q6. Pattern test for hypothesis C (client switch)

```sql
-- A clean time cutover (every rejected account has rt written before T; every healthy one after T)
-- suggests the OAuth client changed at T. Compare against the deployment history (§7.2).
SELECT (a.connected AND a.token_expires_at >= now() - interval '3 hours') AS refreshing_now,
       count(*) AS accounts,
       min(t.rt_at) AS earliest_rt_written,
       max(t.rt_at) AS latest_rt_written
FROM gmb.gmb_accounts a
CROSS JOIN LATERAL (SELECT to_timestamp(
  ('x' || encode(substring(decode(translate(left(a.refresh_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint) AS rt_at) t
WHERE a.refresh_token IS NOT NULL
GROUP BY 1;

ROLLBACK;
```

### Q7. Single-account snapshot, for recovery verification (§8)

Run with `-v acct=<gmb_account_id>`. `rt_ct_fp` is a fingerprint of the **ciphertext**. It changes whenever the column is rewritten and reveals nothing about the token.

```sql
BEGIN TRANSACTION READ ONLY;
SELECT a.id, a.user_id, a.connected, a.updated_at, a.last_refreshed_at, a.token_expires_at,
       (a.refresh_token IS NULL) AS no_refresh_token,
       left(md5(a.refresh_token), 12) AS rt_ct_fp,
       to_timestamp(('x' || encode(substring(decode(translate(left(a.refresh_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint) AS refresh_token_written_at,
       to_timestamp(('x' || encode(substring(decode(translate(left(a.access_token, 12), '-_', '+/'), 'base64') FROM 2 FOR 8), 'hex'))::bit(64)::bigint)  AS access_token_written_at,
       (SELECT max(s.used_at) FROM gmb.oauth_states s WHERE s.user_id = a.user_id) AS last_callback_attempt_at
FROM gmb.gmb_accounts a
WHERE a.id = :'acct';

SELECT l.id, l.enabled, l.review_sync_status, l.last_review_sync_at,
       left(l.last_review_sync_error, 160) AS review_sync_error
FROM gmb.gmb_locations l
WHERE l.gmb_account_id = :'acct';
ROLLBACK;
```

---

## 6. Required log evidence

**Window:** the incident day and the preceding 8 days if retained (the Testing-mode window). GMB container logs rotate at 100 MB per container (F9), so **capture first and analyse second**. Do not share raw nginx lines: they contain client IP and user-agent (F7). Share only the reduced output below.

### 6.1 nginx: the only log that names the account for API calls

```bash
# 1) Real files or stdout symlinks? (The official image symlinks to stdout; here a volume is mounted over the directory.)
docker exec sendlo-nginx ls -l /var/log/nginx/

# 2a) If real files: extract time, account UUID, status, upstream time. IP, UA and referer are dropped.
docker exec sendlo-nginx sh -c 'cat /var/log/nginx/access.log' \
| grep -E '"GET /api/v1/gmb/accounts/[0-9a-f-]{36}/locations' \
| sed -E 's#^[^[]*\[([^]]+)\] "GET /api/v1/gmb/accounts/([0-9a-f-]{36})/locations[^"]*" ([0-9]{3}) .* urt="?([0-9.,-]+)"?.*#\1 \2 \3 \4#' \
> nginx_gmb_locations_reduced.txt

# 2b) If symlinked to stdout, use the container log instead:
# docker logs --since 2026-10-26T00:00:00Z sendlo-nginx 2>/dev/null | grep ... | sed ... (same filters)

# 3) Scope answer: requests per (account, status). Fields: date, tz, uuid, status, urt.
awk '{c[$3" "$4]++} END {for (k in c) print c[k], k}' nginx_gmb_locations_reduced.txt | sort -k2,2 -k3,3
```

**Needed from this step:**

- the number of **distinct account UUIDs** with status 502;
- for each, the first and last 502 timestamp, the last 200 before the first 502, and the request count.

### 6.2 gmb-service API: confirm that each 502 is the token-endpoint failure

```bash
docker logs --timestamps --since 2026-11-03T00:00:00Z --until 2026-11-04T00:00:00Z sendlo-gmb-service 2>&1 \
| grep -E '"google_api.error"|"app_exception"|"http.request"' \
| grep -E 'oauth2.googleapis.com/token|EXTERNAL_SERVICE_ERROR|/gmb/accounts/<id>/locations' \
> gmb_api_token_errors.txt
```

**Correlation method.** Group the lines by `request_id`. Each failing request should show `google_api.error` (url = token endpoint), then `app_exception` (`EXTERNAL_SERVICE_ERROR`), then `http.request` (status 502). Match each request to its nginx line by timestamp (±1 s) and `latency_ms` ≈ `urt`. nginx does not log `X-Request-ID` (F7), so time is the only join key. These lines contain no tokens or Google IDs (F1). The `detail` text contains only the token endpoint URL.

### 6.3 Workers: account and location IDs for background failures

```bash
for c in sendlo-gmb-review-sync-worker sendlo-gmb-profile-retention-worker sendlo-gmb-reply-automation-worker \
         sendlo-gmb-post-retention-worker sendlo-gmb-post-schedule-worker sendlo-gmb-post-series-worker \
         sendlo-gmb-audit-worker sendlo-gmb-location-photo-worker; do
  echo "== $c"
  docker logs --timestamps --since 2026-10-26T00:00:00Z "$c" 2>&1 \
  | grep -E 'oauth2.googleapis.com/token|gmb_discovery_refresh.failed|gmb_account.disconnected_token_refresh_failed|gmb_review_sync.token_rejected_forcing_refresh|gmb_review_sync.location_failed|location_service.profile_sync_failed|gmb_account.connected'
done > gmb_worker_token_events.txt
```

**Needed from this step:**

- `gmb_account_id` and `gmb_location_id` values (join to Q2/Q4);
- the first timestamp at which each account began failing (this is the "death time" for the Q5 signature);
- whether any `gmb_account.disconnected_token_refresh_failed` ever fired.

### 6.4 Connect history for the affected users (gmb-service API logs)

```bash
docker logs --timestamps --since 2026-10-20T00:00:00Z sendlo-gmb-service 2>&1 \
| grep -E '"gmb_account.connected"|"gmb_oauth.callback_token_exchange_failed"|"gmb_oauth.callback_' \
> gmb_connect_events.txt
```

---

## 7. OAuth configuration verification checklist (no secret values revealed)

Every command prints **only** a set/unset flag, a 12-hex-character SHA-256 fingerprint, or a non-secret value.

### 7.1 Consent-screen publishing status (hypothesis B)

1. Find the Google Cloud project behind the production client: its **project number** is the prefix of the client ID before the first `-`. This prints only the project number:

   ```bash
   docker exec sendlo-gmb-service python -c "import os;print(os.environ.get('GMB_CLIENT_ID','').split('-',1)[0] or 'UNSET')"
   ```

2. In Google Cloud Console, open the project with that number. Under **Google Auth Platform → Audience** (older UI: **APIs & Services → OAuth consent screen**), record:
   - **User type** (Internal / External);
   - **Publishing status** (Testing / In production);
   - if Testing, the **test-user** list (record the count only).
3. Under **Google Auth Platform → Clients**, confirm that a Web client exists whose client ID fingerprint equals the one from §7.2. Compute the Console value's fingerprint locally: `printf %s '<client-id-from-console>' | sha256sum | cut -c1-12`.
4. Under **Data access**, confirm `…/auth/business.manage` is listed. Under **Verification Center**, record the verification status.
5. Confirm the client's **Authorized redirect URIs** include the production `GMB_REDIRECT_URI`. That URI is not secret: `docker exec sendlo-gmb-service printenv GMB_REDIRECT_URI`. A mismatch breaks the *code exchange* (`redirect_uri_mismatch`), not refresh, so it cannot cause this symptom. Check it anyway before asking users to reconnect.
6. On the Clients page, check whether the client secret was rotated or an old secret disabled, and record the dates. [EXTERNAL] A wrong secret gives `invalid_client`, not `invalid_grant`.

**Result:** Testing → B is strongly supported (combine with Q5). In production → B is ruled out for the current period, but tokens issued while the app *was* in Testing can still have expired.

### 7.2 Client ID consistency (hypothesis C) and key presence

Consistency across every container that refreshes tokens:

```bash
for c in sendlo-gmb-service sendlo-gmb-review-sync-worker sendlo-gmb-profile-retention-worker \
         sendlo-gmb-reply-automation-worker sendlo-gmb-post-retention-worker sendlo-gmb-post-schedule-worker \
         sendlo-gmb-post-series-worker sendlo-gmb-audit-worker sendlo-gmb-location-photo-worker; do
  printf '%-40s ' "$c"
  docker exec "$c" python -c "
import os, hashlib
def fp(n):
    v = os.environ.get(n, '')
    return n + ('=UNSET' if not v else '=' + hashlib.sha256(v.encode()).hexdigest()[:12])
print(' '.join(fp(n) for n in ('GMB_CLIENT_ID', 'GMB_CLIENT_SECRET', 'TOKEN_ENCRYPTION_KEY', 'GMB_OAUTH_TOKEN_URL')))"
done
```

**Expect** identical fingerprints on every line. Different `GMB_CLIENT_ID` fingerprints between containers would mean tokens minted by the API are refreshed by workers with another client. That would be C, and system-wide.

Change over time (C):

- `.env` is git-ignored (`.gitignore:14`), so the repository holds **no** history of these values.
- Compare the current fingerprint with any recorded in the operator's secrets store or change log.
- Record container recreation times; a recreation is when env changes take effect:

  ```bash
  docker inspect -f '{{.Name}} created={{.Created}} started={{.State.StartedAt}}' $(docker ps -aq --filter name=sendlo-gmb)
  ```

- Compare those times with Q6's cutover, if any.

### 7.3 `TOKEN_ENCRYPTION_KEY`: set, consistent, and not the public default (K)

```bash
docker exec sendlo-gmb-service python -c "
from app.core.config import Settings, get_settings
d = Settings.model_fields['token_encryption_key'].default
print('TOKEN_ENCRYPTION_KEY: PUBLIC DEFAULT IN USE' if get_settings().token_encryption_key == d else 'TOKEN_ENCRYPTION_KEY: non-default')"
```

- Consistency across containers is covered by the §7.2 fingerprints.
- If the default is in use, treat it as a **separate security finding**. Key rotation requires re-encrypting every token row, which is a data migration and out of scope here. Escalate it; do not change the key ad hoc, because a key change makes every stored token undecryptable.
- If fingerprints differ between containers, expect Fernet `InvalidToken` errors (HTTP 500) in the container with the wrong key: `docker logs … | grep -c InvalidToken`.

---

## 8. Account recovery verification checklist

This is for after the **account owner** reconnects. The operator never triggers the reconnect and never reads token values.

**Before the reconnect:**

1. Run **Q7** for the account and save `rt_ct_fp`, `refresh_token_written_at` (T0), `access_token_written_at`, `connected`, and `user_id`.

**Right after the owner reports the reconnect:**

2. Check the gmb-service logs (§6.4) for `gmb_account.connected` with this `gmb_account_id`, and for **no** `gmb_oauth.callback_token_exchange_failed` / `callback_account_already_connected` at that time.
3. Run **Q7** again. Expected:
   - the **same** `id` and `user_id` (same row, so locations, posts and reviews stay attached);
   - `connected = true`;
   - `no_refresh_token = false`;
   - **`refresh_token_written_at` within seconds of `last_callback_attempt_at` and later than T0**, with `rt_ct_fp` changed. This proves Google returned a new refresh token and it was persisted (F15). `prompt=consent` should guarantee this (`google_client.py:540-541`);
   - `last_refreshed_at` ≈ the reconnect time.
4. **If `refresh_token_written_at` is still T0:** Google did not return a refresh token, and the old (dead) one was kept (`gmb_account_repository.py:61-62`). The account **will fail again** at its next access-token expiry. Stop and escalate: this would be a new finding against the `prompt=consent` assumption.

**After at least one access-token lifetime (~1 h, [EXTERNAL]) and one review-sync cycle (F18):**

5. Run **Q7**:
   - `last_refreshed_at` and `access_token_written_at` have advanced past the reconnect time;
   - **`refresh_token_written_at` is unchanged**, because refresh never rewrites it.

   Together these prove that refresh with the *new* token works. If the account has no enabled locations, nothing refreshes in the background; step 5 then needs the owner to open the locations page after an hour.
6. In nginx (§6.1), the account's `/locations` calls return 200. In Q7, `review_sync_status = OK` and `review_sync_error` is null for its enabled locations.

**If B is in play** (Testing mode, or not yet ruled out by Q5):

7. Repeat Q7 at **day 6 and day 8** after the reconnect. Failure appearing between those checks confirms B. Continued success after day 8 rules B out for this token.

---

## 9. Recommended next action for each possible finding

| # | Finding (from §5–§7) | Interpretation | Next action |
|---|---|---|---|
| 1 | nginx shows **one** UUID with 502s; Q2 says `DISCONNECTED`; its 502s start after its `updated_at` | **A2 confirmed**: a disconnected, revoked grant reached through the ungated discovery path (F21, F22) | No reconnect needed unless the owner wants Google back. Prioritise the first audit's Option 8 `connected` guard and the web `useGmbReviewSync` gate (first audit §9). The referer/UA in raw nginx lines (inspected locally, not shared) shows which client made the calls. |
| 2 | One UUID, `CONNECTED_TOKEN_REJECTED` or `_STALE_SUSPECT`; Q5(a) > 0 (other accounts refresh past 7 days); no cutover in Q6 | Account-specific dead grant: **A1 likely** (owner revoked), A3 otherwise | Contact the owner, ask whether they removed Sendlo's access, and have them reconnect. Verify with §8. Code fixes stay P1, not emergency. |
| 3 | Q5(a) = 0, and every rejected/stale account died 6–8 days after `refresh_token_written_at`; Console shows **Testing** | **B confirmed** | Move the consent screen to **In production** (completing Google verification for `business.manage` if prompted). Then ask every affected owner to reconnect. Verify with §8, including step 7. Expect every account connected under Testing to fail on schedule until it reconnects. |
| 4 | Q5(a) = 0, the 7-day pattern holds, but Console shows **In production** | B is likely **historical**: tokens issued while in Testing | Same reconnect plan as #3. Q5(a) should become > 0 over the following week. |
| 5 | Q6 shows a clean cutover at time T; §7.2 shows a fingerprint change or container recreation at T, or fingerprints differ between containers | **C confirmed** | Restore the original client credentials (if the change was unintended), or make every container use one client and have pre-T accounts reconnect. Operator change, outside this audit. System-wide: treat as P0. |
| 6 | Many UUIDs fail, without a 7-day or cutover pattern | System-wide, unexplained | Capture one real `error_description`. This needs a staging reproduction (first audit §12.2 S1) or the first audit's Option 5.2 logging change; ship that change first, since it is diagnostic only. Escalate. |
| 7 | No DB signal (all `CONNECTED_IDLE_UNKNOWN`), but nginx shows 502s for a UUID | Affected account has no enabled locations, so no background refresh | Use the nginx UUID; treat as #2. |
| 8 | Q2 `CONNECTED_NO_REFRESH_TOKEN` for any account | A connect that never stored a refresh token. This would contradict `prompt=consent` (`google_client.py:540-541`). | Have the owner reconnect, and check §8 step 3/4 closely. If it repeats, this is a new code finding. |
| 9 | §7.3 reports **PUBLIC DEFAULT IN USE** | Security exposure, unrelated to `invalid_grant` | Escalate separately. Plan a controlled key rotation with re-encryption; never swap the key in place. |
| 10 | Logs for the window have already rotated away (F9) | Scope must come from the DB alone | Rely on Q2–Q6. Use `last_review_sync_error` timestamps (`updated_at`) as an approximate death time. |

**In every branch:**

- Record the outcome in this document before any implementation starts.
- Do not bulk-update `connected`; a dead grant re-marked as connected fails immediately.
- The code remediation and its ordering stay as approved (or not) in the first audit; this document does not change them.

---

## 10. Commands executed and files changed during this investigation

### Commands (all on the audit workstation; none against production)

| # | Command (summarised) | Purpose |
|---|---|---|
| 1 | `cat`/`sed`/`grep` on `gmb-service/app/models/base.py`, `shared-lib/sendlo_shared/models/base.py`, `gmb-service/alembic/env.py`, `alembic/versions/0081fdd5e141_init.py` | Schema name, mixins, base tables |
| 2 | `grep` `postgres_schema` in `app/core/config.py`; `sed` the init migration; `grep` `gmb_accounts` / `add_column('gmb_locations'` across `alembic/versions` | Columns; confirm no later `gmb_accounts` changes |
| 3 | `sed`/`grep` on `b92c19f32044_review_sync.py`, `9be8d23cf9a1_gmb_profile_sync.py`, `app/models/enums.py`, `app/models/gmb_location.py` | Sync-status columns and enum values |
| 4 | `sed` on `app/services/location_service.py:440-462`, `app/repositories/gmb_location_repository.py:150-205` | Stored error text; worker selection criteria |
| 5 | Wrote `probe_path_redaction.py` **in the session scratchpad** (outside the repo); ran it with `automation-service/.venv_test` Python | [PROBE] F1/F2: pure string test of `redact_google` |
| 6 | `ls infra`; `find` nginx confs; `grep` `log_format`/`access_log`; `grep` compose logging; `grep` the shared middleware | Log sources and fields |
| 7 | `sed` on `infra/nginx/nginx.conf:28-40`, `shared-lib/sendlo_shared/middleware/__init__.py:12-40`; `grep` the shared logging, `headers.py`, nginx `proxy_set_header`, compose nginx | Log format, request-ID handling |
| 8 | `grep` `set_request_context(`; compose nginx volumes; nginx `location .*gmb` | Whether `user_id` is set; nginx log volume |
| 9 | `sed` on `infra/nginx/conf.d/sendlo.conf` (124-130, 556-562, 311-330); `grep` container names in compose | `access_log off` scope; container names |
| 10 | `ls infra/postgres`; `grep` roles/grants; `sed` compose postgres **with the password redacted by `sed`**; `grep` `DATABASE_URL`/`POSTGRES_*` in `gmb-service/.env.example` **with credentials redacted** | DB name, role, absence of a read-only role |
| 11 | `grep` writers of `.refresh_token =` / `.access_token =`; `grep` `MultiFernet`/`rotate` | F15 |
| 12 | Wrote `probe_fernet_header.py` **in the session scratchpad**; ran it with `automation-service/.venv_test` Python, using a **throwaway generated key and synthetic plaintext** | [PROBE] F16 |
| 13 | `docker ps --format '{{.Names}}\t{{.Status}}'` | Detected the running local stack (see the local environment note); **not** queried further |
| 14 | `grep` `model_config`/`env_file` in `app/core/config.py`; `grep` `version_table` in `alembic/env.py`; `cat .dockerignore`; `grep` `FROM`/`COPY` in `gmb-service/Dockerfile` | F19 |
| 15 | `sed` `app/core/config.py:1-15`; `grep` `BaseServiceSettings` model config; `sed`/`grep` `alembic/env.py` | Settings source |
| 16 | `grep` review-sync and profile-refresh interval defaults in `app/core/config.py`; `grep` the `gmb_account.connected` log in `app/services/oauth_service.py` | F18; F10 |

The first audit's content was used from the same working session; it was not re-read from disk. No command read any `.env` value, token, secret or key. No database, container log, or Google endpoint was contacted.

### Files changed

| File | Change |
|---|---|
| `backend/docs/audits/GMB_OAUTH_PRODUCTION_IMPACT.md` | **Created** (this document) |

The two probe scripts live in the session scratchpad, outside the repository. No other file was created or modified. The first audit was **not** edited; its §7.1 inference is corrected here (§1, F1).
