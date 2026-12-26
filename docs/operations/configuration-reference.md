# Backend Configuration Reference

**Scope:** every environment variable the backend reads, per service, plus the Compose-level variables.
**Audience:** backend developers, DevOps/deployment engineers, QA.
**Last verified:** 2026-10-12 against `main` @ `ee0f90d` (SENDLO-BACKEND-DOC-AUDIT-1). notification-service section updated 2026-12-22 (Unified Notifications Phase 0).
**How it was verified:** source only. Each service's `Settings` class was introspected at class level
(`Settings.model_fields`: alias, type, code default). `Settings` was never instantiated and no `.env`
file was read, so nothing below reflects any real environment. "In `.env.example`" compares the variable
name against that service's tracked `.env.example`, commented-out lines included. **Production values were
not inspected.** Whether a given deployment sets a variable can only be checked on that host.

Related: [workers, queues and operations runbook](runbook.md) ·
[coverage audit](../audits/backend-documentation-coverage.md) ·
[architecture/11-infrastructure.md](../architecture/11-infrastructure.md) ·
[ci-and-quality-gates.md](../ci-and-quality-gates.md).

## 1. How configuration is loaded

- Every service subclasses `sendlo_shared.config.BaseServiceSettings`
  ([`shared-lib/sendlo_shared/config/__init__.py`](../../shared-lib/sendlo_shared/config/__init__.py)), a
  pydantic-settings class with `env_file=".env"`, `case_sensitive=False`, `extra="ignore"`.
- Process environment variables override the `.env` file. Unknown variables are ignored silently, so a
  misspelled name has no effect and raises no error.
- `.env` is resolved relative to the **process working directory**. In Docker that is the image's
  `WORKDIR`. Compose also injects each service's `.env` via `env_file:`.
- No application code reads `os.environ`/`os.getenv` directly (verified by search across every service's
  `app/`, `shared-lib` and `ai-lib`). `Settings` is the only configuration path.
- The only `REVIEW_SMOKE_*` variables in `review-service/.env.example` are read by the opt-in test
  `review-service/tests/test_real_provider_smoke.py`, not by the service.

## 2. Compose-level variables (repo-root `.env`)

| Variable | Read by | Required | Default | Notes |
|---|---|---|---|---|
| `MINIO_ROOT_PASSWORD` | `docker-compose.yml` (`minio` service) | **Yes** — Compose refuses to start any service without it (`${MINIO_ROOT_PASSWORD:?…}`) | none | Secret. Services that use MinIO need a matching `MINIO_SECRET_KEY` (auth, gmb, review). |
| `MINIO_IMAGE` | `docker-compose.yml` (`minio` service) | New environments only | the old pinned image, which can no longer be downloaded | **Leave it unset where a `minio-data` volume exists.** See [MinIO image](../ci-and-quality-gates.md#minio-image). |
| `NGINX_HTTP_PORT` | `docker-compose.yml` (`nginx` ports) | No | `8010` | Host port published for Nginx's port 80. |
| `DOMAIN`, `NGINX_HTTPS_PORT` | nothing | — | — | Present in the root `.env.example`, but no Compose file or Nginx config reads them, and port 443 is not published. Stale. |

## 3. Settings that must agree across services

| Setting | Must match across | What breaks if it doesn't |
|---|---|---|
| `JWT_SECRET_KEY`, `JWT_ALGORITHM`, `JWT_ISSUER`, `JWT_AUDIENCE` | All creator-facing services (everything except `admin-service`) | Every authenticated request to the mismatched service returns `401` (`decode_token` validates `iss`/`aud`, see `shared-lib/sendlo_shared/security/jwt.py`). |
| `JWT_*` on `admin-service` | admin-service only — deliberately a **different** secret/issuer/audience (`sendlo-admin` / `sendlo-admin-api`) | Admin and creator tokens must never be interchangeable. |
| `ADMIN_SERVICE_CREDENTIAL` | `admin-service` and every service it calls; also used as the peer-service credential (`build_service_auth_dependency`) | Proxied admin calls and internal peer lookups return `401`. The tracked `.env.example` files use different placeholder strings for this (see `docs/ci-and-quality-gates.md`). |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | `auth-service`, `gmb-service`, `review-service` and the root `MINIO_ROOT_*` | Avatar, business-image, GMB logo and GMB post-image uploads fail. `gmb-service/.env.example` has **no** `MINIO_*` entries at all (see §6). |
| WhatsApp `META_APP_ID` / `META_APP_SECRET` | `whatsapp-service` (both) and `webhook-service` (`META_APP_SECRET`): the app that owns the WhatsApp product | Every connect is refused or fails, or every webhook fails its signature check. `whatsapp-service` refuses to start with only one of the two; with none, it does not check tokens or subscribe WABAs (WA-3). |
| `*_SERVICE_URL` (peer base URLs) | `admin-service`, `notification-service`, `gmb-service` (`REVIEW_SERVICE_URL`) and others | The calling feature returns `502`/fails closed. |
| `TOKEN_ENCRYPTION_KEY` | **Per service** (`instagram-service`, `gmb-service`, `whatsapp-service` each encrypt their own tokens) | Changing it without re-encrypting makes every stored OAuth/system-user token undecryptable. Not shared; do not "sync" it. |

## 4. Feature flags and provider modes

Defaults are the **code** defaults. A deployment's `.env` may differ.

| Variable | Service | Default | Behaviour when off / default |
|---|---|---|---|
| `REQUIRE_INSTAGRAM_CONNECTION` | automation | `true` | `false` skips only the Instagram-connected gate for `/automation/*`. Email/phone/credential gates still apply. |
| `GMB_PROFILE_REFRESH_ENABLED` | gmb | `true` | Off: the review-sync worker stops refreshing enabled locations' Google profile, so a location's 30-day Content clock can expire and its sync/posting stop. |
| `GMB_REPLY_AI_PROVIDER`, `GMB_POST_AI_PROVIDER`, `GMB_AUDIT_AI_PROVIDER` | gmb | `template` | `template`/`none` are deterministic (no AI call). Any other value means "remote": provider chain and models come from review-service's Super Admin AI configuration; only the API keys (`GMB_OPENAI_API_KEY`, `GMB_GEMINI_API_KEY`, `GMB_XAI_API_KEY`) are local. |
| `GMB_POST_IMAGE_MODE` | gmb | `off` | `off`: no post images are generated. Remote mode uses Super Admin's central image configuration. Needs `MINIO_*` and a reachable `GMB_POST_IMAGE_PUBLIC_BASE_URL`. |
| `GMB_POST_AUTO_APPROVAL_ENABLED` | gmb | `false` | Global kill switch for consented auto-approval of series posts. Off: the system never approves; already auto-approved schedules fail at fire time. |
| `GMB_LOCATION_PHOTOS_ENABLED` | gmb | `false` | GMB-PHOTOS-1 business photos. Off: `POST /gmb/locations/{id}/photos`, retry, Google delete and sync return `409 FEATURE_DISABLED`; `gmb-location-photo-worker` makes no Google call (it still runs the photo retention sweeps). Listing, preview and local delete stay available. Needs `MINIO_*`. |
| `GMB_AUDIT_PERFORMANCE_ENABLED` | gmb | `false` | Off: the audit's Performance domain is `UNAVAILABLE` / `INSUFFICIENT_DATA` (never a zero score). Turn on only after the Performance API is enabled in the Google Cloud project. |
| `GMB_ANALYTICS_ENABLED` | gmb | `false` | Task 16. Off: `gmb-performance-worker` makes no Google call and the Google figures in `/gmb/analytics/*` are `unavailable`; reviews, posts and automation still work. Turn on only after migration `d7b4e2f9a1c6` and the legal review ([runbook §5.6](runbook.md#56-business-analytics-task-16)). |
| `GMB_AUDIT_VERIFICATION_ENABLED`, `GMB_AUDIT_PLACE_ACTIONS_ENABLED` | gmb | `true` | Off: those audit collectors are skipped. |
| `GMB_AUDIT_SCHEDULES_ENABLED` | gmb | `false` | Off: creating/resuming a schedule returns `409 SCHEDULES_DISABLED`; the worker queues no scheduled runs; existing schedules are untouched. |
| `GMB_PLACES_ENABLED` | gmb | `false` | Off: the Places client refuses before any network call. A key being present does not enable it. No caller exists yet. |
| `GMB_FIX_ENABLED` | gmb | `false` | Off: fix proposals cannot be created, edited, approved or retried (409 `FIX_DISABLED`); the Action Center never reports `AI_PROPOSAL`; `gmb-fix-worker` runs only retention sweeps and makes **no Google call**. Reads, reject and cancel stay available. Enabling it is a separately authorised release step (deploy, owner reconnect, a live run on a Sendlo-owned test profile). |
| `GMB_SERVICES_FIX_ENABLED` | gmb | `false` | GMB-AUTOFIX-P3 (in development): owner-approved services (`serviceItems`) fixes. Proposals, options and approval need only this flag; executing approved services fixes (the only Google writes) needs **both** this and `GMB_FIX_ENABLED`. Neither flag enables the other kind: description fixes are unaffected by this one. Off (the only supported value until P3 is released): no services fix can be proposed, approved or written. Enabling it is a separately authorised release step (P3.10). |
| `REVIEW_AI_PROVIDER` | review | `none` | `template`/`none` select built-in behaviour. Enabled rows in `review.ai_provider_configs` with a matching env key engage the real `ProviderRouter` regardless (authoritative). |
| `REVIEW_QUESTIONNAIRE_AI_PROVIDER` | review | `template` | `none` disables questionnaire draft generation. Config-time only; never used in the public customer flow. |
| `REVIEW_AI_PROVIDER_ZERO_RETENTION` | review | `false` | Assertion only. The app cannot enforce provider-side retention. |
| `APPLE_SIGN_IN_ENABLED` | auth | `false` | Off: every `/api/v1/auth/apple/*` route returns `404` and no `APPLE_*` setting is required. On: `APPLE_TEAM_ID`, `APPLE_KEY_ID`, `APPLE_CLIENT_IDS` and a P-256 `APPLE_PRIVATE_KEY` must be valid or the service refuses to start (added 2026-10-14). |
| `REFRESH_REPLAY_ENABLED` | auth | `false` | On: a repeated `/auth/refresh` with the same token and the same `operation_id` returns the same new refresh token while that one is unused. Off: every reuse of a consumed refresh token ends the session. Operations are recorded either way ([runbook §3.6](runbook.md#36-auth-service-release-with-migration-d7a1f3c8e5b2-refresh-replay)). |
| `SESSION_REVOCATION_EVENTS_ENABLED` | auth | `false` | M-A Phase 2. Off: auth-service publishes the session events exactly as before. On: `auth.session_revoked` for logout, refresh-token reuse, suspension, deletion and a released sign-up, and `kept_session_id`/`sessions_revoked` on `auth.security_event`, so notification-service switches off only the devices of the sessions that ended. The events are stored with each revocation (`auth.session_event_outbox`, migration `b9e2d7c4a1f8`) and published by `auth-session-event-publisher`, retried until RabbitMQ routes them. Turn on after notification-service runs migrations `e7b2c4d9a1f6` + `a4f1c8e2d9b7` and its new code; turned on earlier, events wait in the outbox. On without auth migration `b9e2d7c4a1f8`: auth-service refuses to start ([PUSH_SESSION_VALIDATION.md](../notifications/PUSH_SESSION_VALIDATION.md#deployment-order-and-rollback-phase-2)). |
| `APNS_USE_SANDBOX` | notification | `true` | Fallback APNs host for an iOS device registered without `apns_environment` (Unified Notifications Phase 0). A device registered with `apns_environment` uses its own host. |

### Inert or no-op base flags

These exist on every service via `BaseServiceSettings` but **change nothing**:

| Variable | Status (verified by searching every service + shared-lib) |
|---|---|
| `ENABLE_RATE_LIMIT`, `RATE_LIMIT_PER_MINUTE` | Never read. Rate limits are hard-coded per route or come from service-specific `*_RATE_LIMIT_*` settings; setting `ENABLE_RATE_LIMIT=false` does **not** disable them. |
| `ENABLE_REDIS_CACHE`, `ENABLE_ANALYTICS` | Never read. |
| `ENABLE_METRICS`, `ENABLE_TRACING` | Read by `create_app`, but `configure_metrics`/`configure_tracing` only log "not yet implemented". No `/metrics` endpoint or tracer exists. |

## 5. Secrets: names, handling and fail-safe behaviour

Secret **names** are flagged in the tables below. No value appears in this document. Code defaults for
secrets are shown only as *(empty)* or *(placeholder — must be set)*.

Verified behaviour that deployers need to know:

- **Google OAuth (`auth-service`):** `GOOGLE_CLIENT_ID` must be the **Web application** client — it is the
  only accepted id_token audience (no allow-list) and the client whose secret (`GOOGLE_CLIENT_SECRET`)
  redeems every code, including future native-SDK codes. `GOOGLE_REDIRECT_URI` is used only when a request
  omits `redirect_uri` or sends `null`; an explicit empty string is forwarded to Google as empty (native
  Google Sign-In SDK codes; since 2026-10-14). iOS/Android OAuth clients are app-side only; nothing about them is configured here.
- **`auth-service` refuses to start with Apple Sign-In enabled but misconfigured** (added 2026-10-14):
  missing/malformed `APPLE_TEAM_ID`/`APPLE_KEY_ID`, empty `APPLE_CLIENT_IDS`, an `APPLE_PRIVATE_KEY` that is
  not a P-256 PEM, or — with `ENVIRONMENT=production` — the development `TOKEN_ENCRYPTION_KEY`. Errors name
  the setting, never its value; auth-service `Settings` also sets `hide_input_in_errors` so a settings
  validation error never echoes env values into logs. `APPLE_PRIVATE_KEY` must be a key created for Sign
  in with Apple — **never** a `secrets/AuthKey_*.p8` file tracked in git. The key was rotated on 2026-10-14
  (the previous key `R4KK9RXS66` was exposed); `APPLE_KEY_ID` and `APPLE_PRIVATE_KEY` must both come from
  the replacement key. `APPLE_CLIENT_IDS` is `com.sendlo.mobile` (the iOS bundle ID). The PEM may be given
  on one line with literal `\n` separators.
- **`webhook-service` refuses to start in production without real Meta secrets** (WA-2, 2026-12-23). With
  `ENVIRONMENT=production` it needs a non-placeholder `META_APP_SECRET` and a non-placeholder
  `META_VERIFY_TOKEN` of at least 16 characters. The service also receives Instagram webhooks, so **check both
  values before deploying**. The guard depends on `ENVIRONMENT`; with any other value an empty
  `META_APP_SECRET` still makes every webhook POST fail its signature check.
- **`whatsapp-service` refuses to start with placeholder secrets** (unconditionally in production;
  auth-service's guard above applies only while Apple Sign-In is enabled). With `ENVIRONMENT=production` its
  `Settings` validator rejects the development `TOKEN_ENCRYPTION_KEY`, `JWT_SECRET_KEY` and known
  `ADMIN_SERVICE_CREDENTIAL` placeholders
  ([`whatsapp-service/app/core/config.py`](../../whatsapp-service/app/core/config.py)).
- **`instagram-service`, `gmb-service` and `admin-service` do the same** through the shared
  `reject_example_secrets` ([`example_secrets.py`](../../shared-lib/sendlo_shared/config/example_secrets.py)).
  With `ENVIRONMENT=production`, their API, workers and Alembic commands stop with
  `Production configuration error: <VARIABLES> must not use the example/default value…`. The message names every
  affected variable and never shows a value.

  | Service | Variables checked |
  |---|---|
  | `instagram-service` | `JWT_SECRET_KEY`, `ADMIN_SERVICE_CREDENTIAL`, `TOKEN_ENCRYPTION_KEY` |
  | `gmb-service` | `JWT_SECRET_KEY`, `ADMIN_SERVICE_CREDENTIAL`, `TOKEN_ENCRYPTION_KEY`, `MINIO_SECRET_KEY` |
  | `admin-service` | `JWT_SECRET_KEY`, `ADMIN_SERVICE_CREDENTIAL`, `ADMIN_BOOTSTRAP_SECRET` (may stay unset) |

  Refused are the encryption keys printed in this repository and anything containing `change-me`. **A variable that
  is missing counts as well**, because its code default is an example value; `MINIO_SECRET_KEY` is missing from
  `gmb-service/.env.example`, so check it in particular. `development`, `test` and `staging` are not affected.
  `webhook-service` checks its Meta secrets instead (above); the remaining services have no such check.
- **Before deploying this to production**, follow the check in
  [runbook §3.3](runbook.md#33-check-before-deploying-the-example-secret-guard).
- **Don't answer a refused `TOKEN_ENCRYPTION_KEY` by just setting a new one.** Stored OAuth tokens are encrypted with
  the current key and become unreadable with another; they have to be re-encrypted, or every account reconnected.
- **`payment-service`'s webhook secret is not fail-closed.** `RAZORPAY_WEBHOOK_SECRET` defaults to empty, and
  neither the settings class nor the verifier rejects an empty secret. Always set it in every
  internet-reachable environment (`webhook-service` rejects an empty `META_APP_SECRET` since WA-2). Recorded as
  finding F-07 in the [coverage audit](../audits/backend-documentation-coverage.md#5-findings).
- `auth-service`'s `OTP_HMAC_SECRET` and `REGISTRATION_SESSION_SECRET`, and `review-service`'s
  `REVIEW_IP_HASH_SALT`, default to placeholder strings. Rotating `REGISTRATION_SESSION_SECRET` invalidates
  in-flight registrations (they return `404` and restart); rotating `OTP_HMAC_SECRET` invalidates
  outstanding OTPs.
- Generate a Fernet key with
  `python -c "from sendlo_shared.security import generate_encryption_key as g; print(g())"`.
- Real credential files are committed under `secrets/` (see `AGENTS.md` §12 and
  `architecture/09-security-tenancy.md`). Do not add more.

## 6. `.env.example` coverage

| Service | Service-specific settings | Absent from `.env.example` |
|---|---|---|
| `admin-service` | 21 | 1 |
| `analytics-service` | 7 | 0 |
| `auth-service` | 38 | 0 |
| `automation-service` | 6 | 0 |
| `gmb-service` | 165 | 81 |
| `instagram-service` | 41 | 17 |
| `notification-service` | 50 | 1 |
| `payment-service` | 19 | 2 |
| `review-service` | 70 | 0 |
| `usage-service` | 5 | 1 |
| `webhook-service` | 8 | 0 |
| `whatsapp-service` | 15 | 1 |
| **Total** | **423** | **104** |
The largest gap is `gmb-service`: its post-image, post-schedule, post-series, retention, reply-automation,
owner-services, logo and MinIO settings were added in code without matching `.env.example` entries. That
includes `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY` and `MINIO_SECURE`, whose absence from a
production `gmb-service/.env` was a recorded image-feature blocker. `instagram-service` is missing its queue
names, delivery/workflow polling and Meta/follow-gate rate-limit settings. All of these fall back to the code
defaults listed below, so a missing entry changes nothing unless a deployment needs a non-default value.

**Why the `.env.example` files were not edited in this audit:** CI copies each service's `.env.example` into
its container (`.github/workflows/ci.yml`), so editing them changes CI inputs. That is a separate,
reviewable change. The tables below are the authoritative list until then.

## 7. Base settings (every service)

Inherited from `BaseServiceSettings`. A service's own table repeats a base variable only when it overrides
the default (for example `SERVICE_NAME`, `POSTGRES_SCHEMA`, and admin-service's `JWT_*`).

| Variable | Type | Code default | Secret | Notes |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"sendlo-service"` |  | |
| `SERVICE_VERSION` | str | `"0.1.0"` |  | |
| `ENVIRONMENT` | Environment | `"development"` |  | |
| `DEBUG` | bool | `false` |  | |
| `DATABASE_URL` | str | `"postgresql+asyncpg://sendlo:sendlo@localhost:5432/sendlo"` |  | |
| `POSTGRES_SCHEMA` | str | `"public"` |  | |
| `DB_POOL_SIZE` | int | `10` |  | |
| `DB_MAX_OVERFLOW` | int | `20` |  | |
| `DB_ECHO` | bool | `false` |  | |
| `REDIS_URL` | str | `"redis://localhost:6379/0"` |  | |
| `RABBITMQ_URL` | str | `"amqp://sendlo:sendlo@localhost:5672/"` |  | |
| `JWT_SECRET_KEY` | str | *(placeholder — must be set)* | yes | |
| `JWT_ALGORITHM` | str | `"HS256"` |  | |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | int | `15` |  | |
| `REFRESH_TOKEN_EXPIRE_DAYS` | int | `30` |  | |
| `JWT_ISSUER` | str | `"sendlo"` |  | |
| `JWT_AUDIENCE` | str | `"sendlo-api"` |  | |
| `ADMIN_SERVICE_CREDENTIAL` | str | *(placeholder — must be set)* | yes | |
| `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` | bool | `false` |  | See below |
| `ACCOUNT_RESTRICTION_AUTH_URL` | str | `"http://auth-service:8000"` |  | See below |
| `ACCOUNT_RESTRICTION_REFRESH_SECONDS` | float | `15.0` |  | See below |
| `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS` | float | `60.0` |  | See below |
| `CORS_ORIGINS` | list[str] | `[]` |  | |
| `LOG_LEVEL` | str | `"INFO"` |  | |
| `RATE_LIMIT_PER_MINUTE` | int | `60` |  | |
| `ENABLE_ANALYTICS` | bool | `false` |  | |
| `ENABLE_REDIS_CACHE` | bool | `true` |  | |
| `ENABLE_RATE_LIMIT` | bool | `true` |  | |
| `ENABLE_METRICS` | bool | `false` |  | |
| `ENABLE_TRACING` | bool | `false` |  | |
### Account-restriction enforcement

The four `ACCOUNT_RESTRICTION_*` settings exist everywhere but are read only by the **seven gated services**:
`automation-service`, `instagram-service`, `notification-service`, `review-service`, `whatsapp-service`,
`gmb-service` and `payment-service`. Each one's `.env.example` lists them (checked by a test).

- `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED`: off, the service and its workers act for a restricted account as for any
  other. It is read at process start, so after a change **every container of the service** must be recreated, workers
  included. A deletion, and a new deletion request, are refused unless all seven services and their workers confirm it.
- `ACCOUNT_RESTRICTION_AUTH_URL`: auth-service's internal address, the source of the restricted set.
- `ACCOUNT_RESTRICTION_REFRESH_SECONDS`: how old a copy may get before a refresh is attempted.
- `ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS`: how long a copy that can't be refreshed is still trusted; after that the
  state is unknown and the action is refused. Must be at least the refresh time. The manual hard delete waits this long
  plus 15 s, and refuses to run above 105 s.

auth-service asks the seven services before it accepts a new deletion request, at `AUTOMATION_SERVICE_URL`,
`INSTAGRAM_SERVICE_URL`, `NOTIFICATION_SERVICE_URL`, `REVIEW_SERVICE_URL`, `WHATSAPP_SERVICE_URL`, `GMB_SERVICE_URL` and
`PAYMENT_SERVICE_URL` (defaults: `http://<service>:8000`; added 2026-12-16, not in the generated table below).

Workers and the status probe: [runbook §5.1](runbook.md#51-account-deletion-pipeline-sendlo-v11).

## 8. Per-service settings (generated)

Generated 2026-10-12 from `Settings.model_fields` at `ee0f90d`. `**required**` means the field has no code
default. Regenerate after any `app/core/config.py` change; the method is in
[the coverage audit §3](../audits/backend-documentation-coverage.md#3-method).

### `admin-service` — 21 service-specific settings (1 absent from `.env.example`)

Source: [`admin-service/app/core/config.py`](../../admin-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"admin-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"admin"` |  | yes |
| `JWT_SECRET_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `JWT_ISSUER` | str | `"sendlo-admin"` |  | yes |
| `JWT_AUDIENCE` | str | `"sendlo-admin-api"` |  | yes |
| `AUTH_SERVICE_URL` | str | `"http://auth-service:8000"` |  | yes |
| `PAYMENT_SERVICE_URL` | str | `"http://payment-service:8000"` |  | yes |
| `ANALYTICS_SERVICE_URL` | str | `"http://analytics-service:8000"` |  | yes |
| `USAGE_SERVICE_URL` | str | `"http://usage-service:8000"` |  | **no** |
| `AUTOMATION_SERVICE_URL` | str | `"http://automation-service:8000"` |  | yes |
| `INSTAGRAM_SERVICE_URL` | str | `"http://instagram-service:8000"` |  | yes |
| `NOTIFICATION_SERVICE_URL` | str | `"http://notification-service:8000"` |  | yes |
| `REVIEW_SERVICE_URL` | str | `"http://review-service:8000"` |  | yes |
| `REVIEW_QUESTIONNAIRE_GENERATE_TIMEOUT_SECONDS` | float | `60.0` |  | yes |
| `WHATSAPP_SERVICE_URL` | str | `"http://whatsapp-service:8000"` |  | yes |
| `SERVICE_CALL_TIMEOUT_SECONDS` | float | `10.0` |  | yes |
| `ADMIN_BOOTSTRAP_EMAIL` | str \| None | `null` |  | yes |
| `ADMIN_BOOTSTRAP_SECRET` | str \| None | *(empty)* | yes | yes |
| `DEFAULT_PAGE_SIZE` | int | `25` |  | yes |
| `MAX_PAGE_SIZE` | int | `100` |  | yes |
| `CAMPAIGN_CONFIRMATION_THRESHOLD` | int | `100` |  | yes |

### `analytics-service` — 7 service-specific settings (0 absent from `.env.example`)

Source: [`analytics-service/app/core/config.py`](../../analytics-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"analytics-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"analytics"` |  | yes |
| `EVENT_CONSUMER_QUEUE` | str | `"analytics-service.raw_events"` |  | yes |
| `AGGREGATION_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | yes |
| `AGGREGATION_LOOKBACK_DAYS` | int | `3` |  | yes |
| `CLIENT_EVENT_RATE_LIMIT_PER_MINUTE` | int | `120` |  | yes |
| `CLIENT_EVENT_BATCH_MAX_SIZE` | int | `50` |  | yes |

### `auth-service` — 43 service-specific settings (0 absent from `.env.example`)

Source: [`auth-service/app/core/config.py`](../../auth-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"auth-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"auth"` |  | yes |
| `OTP_LENGTH` | int | `6` |  | yes |
| `OTP_EXPIRE_SECONDS` | int | `300` |  | yes |
| `OTP_RESEND_COOLDOWN_SECONDS` | int | `60` |  | yes |
| `OTP_MAX_ATTEMPTS` | int | `5` |  | yes |
| `OTP_HMAC_SECRET` | str | *(placeholder — must be set)* | yes | yes |
| `OTP_MAX_PER_DAY_PER_IDENTIFIER` | int | `10` |  | yes |
| `OTP_MAX_PER_DAY_PER_DESTINATION` | int | `20` |  | yes |
| `OTP_MAX_PER_DAY_PER_IP` | int | `100` |  | yes |
| `RECOVERY_SESSION_TTL_SECONDS` | int | `900` |  | yes |
| `REGISTRATION_SESSION_TTL_SECONDS` | int | `1800` |  | yes |
| `REGISTRATION_SESSION_SECRET` | str | *(placeholder — must be set)* | yes | yes |
| `SMTP_HOST` | str | `""` |  | yes |
| `SMTP_PORT` | int | `587` |  | yes |
| `SMTP_USERNAME` | str | `""` |  | yes |
| `SMTP_PASSWORD` | str | *(empty)* | yes | yes |
| `SMTP_FROM_EMAIL` | str | `"noreply@sendlo.app"` |  | yes |
| `SMTP_USE_TLS` | bool | `true` |  | yes |
| `MSG91_API_KEY` | str | *(empty)* | yes | yes |
| `MSG91_SENDER_ID` | str | `"SENDLO"` |  | yes |
| `MSG91_TEMPLATE_ID` | str | `""` |  | yes |
| `GOOGLE_CLIENT_ID` | str | `""` |  | yes |
| `GOOGLE_CLIENT_SECRET` | str | *(empty)* | yes | yes |
| `GOOGLE_REDIRECT_URI` | str | `""` |  | yes |
| `MINIO_ENDPOINT` | str | `"minio:9000"` |  | yes |
| `MINIO_ACCESS_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `MINIO_SECRET_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `MINIO_SECURE` | bool | `false` |  | yes |
| `MINIO_AVATARS_BUCKET` | str | `"avatars"` |  | yes |
| `AVATAR_PUBLIC_BASE_URL` | str | `"http://localhost/avatars"` |  | yes |
| `AVATAR_MAX_BYTES` | int | `5242880` |  | yes |
| `TOKEN_ENCRYPTION_KEY` | str | *(public development Fernet key — must be set)* | yes | yes |
| `APPLE_SIGN_IN_ENABLED` | bool | `false` |  | yes |
| `APPLE_TEAM_ID` | str | `""` |  | yes |
| `APPLE_CLIENT_IDS` | str (comma-separated) | `""` |  | yes |
| `APPLE_KEY_ID` | str | `""` |  | yes |
| `APPLE_PRIVATE_KEY` | str (PEM) | *(empty)* | yes | yes |
| `APPLE_ID_TOKEN_MAX_AGE_SECONDS` | int | `600` |  | yes |
| `APPLE_LINK_REAUTH_MAX_AGE_SECONDS` | int | `600` |  | yes |
| `REFRESH_REPLAY_ENABLED` | bool | `false` |  | yes |
| `SESSION_REVOCATION_EVENTS_ENABLED` | bool | `false` |  | yes |
| `SESSION_EVENT_OUTBOX_POLL_INTERVAL_SECONDS` | float | `1.0` |  | yes |
| `SESSION_EVENT_OUTBOX_BATCH_SIZE` | int | `100` |  | yes |
| `SESSION_EVENT_OUTBOX_STALE_SECONDS` | int | `120` |  | yes |
| `SESSION_EVENT_OUTBOX_BACKLOG_LOG_SECONDS` | int | `60` |  | yes |

### `automation-service` — 6 service-specific settings (0 absent from `.env.example`)

Source: [`automation-service/app/core/config.py`](../../automation-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"automation-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"automation"` |  | yes |
| `INSTAGRAM_SERVICE_BASE_URL` | str | `"http://instagram-service:8000"` |  | yes |
| `COMMENT_EVENTS_QUEUE` | str | `"comment_events"` |  | yes |
| `REQUIRE_INSTAGRAM_CONNECTION` | bool | `true` |  | yes |
| `CAPABILITY_EVENTS_QUEUE` | str | `"capability_events"` |  | yes |

### `gmb-service` — 202 service-specific settings (90 absent from `.env.example`)

Source: [`gmb-service/app/core/config.py`](../../gmb-service/app/core/config.py) (each field's comment there explains what it controls).

> **Google OAuth client — publishing status (not an environment variable).** The Google Cloud OAuth
> consent screen behind `GMB_CLIENT_ID` must be **External + In production**. In **Testing** status
> Google expires refresh tokens 7 days after they are issued for any scope beyond basic profile
> (`business.manage` is), so every connected account fails with `invalid_grant` a week after each
> (re)connect. Production showed exactly that signature from 2026-09-29 to 2026-11-20; the Console
> setting itself has **not yet been verified** (owner action: Google Auth Platform → Audience →
> Publishing status). Moving to In production does not revive expired tokens — affected owners must
> reconnect once. Diagnosis without Console access: the `gmb_account.connected` log line carries
> `refresh_token_expires_in` (seconds; present only for a time-limited grant, ~604800 in Testing), and a
> rejected refresh logs `gmb_account.grant_invalid` with Google's `oauth_error`/`oauth_error_description`
> and the account id. `invalid_client`/`unauthorized_client`/`redirect_uri_mismatch` (`google_oauth.token_error`,
> level ERROR) indicate a `GMB_CLIENT_ID`/`GMB_CLIENT_SECRET`/`GMB_REDIRECT_URI` mismatch instead, and
> never disconnect accounts.

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"gmb-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"gmb"` |  | yes |
| `GMB_CLIENT_ID` | str | `""` |  | yes |
| `GMB_CLIENT_SECRET` | str | *(empty)* | yes | yes |
| `GMB_REDIRECT_URI` | str | `"http://localhost:8022/api/v1/gmb/oauth/callback"` |  | yes |
| `GMB_OAUTH_AUTHORIZE_BASE_URL` | str | `"https://accounts.google.com/o/oauth2/v2/auth"` |  | yes |
| `GMB_OAUTH_TOKEN_URL` | str | `"https://oauth2.googleapis.com/token"` |  | yes |
| `GMB_OAUTH_REVOKE_URL` | str | `"https://oauth2.googleapis.com/revoke"` |  | yes |
| `GMB_USERINFO_URL` | str | `"https://openidconnect.googleapis.com/v1/userinfo"` |  | yes |
| `GMB_ACCOUNT_MANAGEMENT_BASE_URL` | str | `"https://mybusinessaccountmanagement.googleapis.com/v1"` |  | yes |
| `GMB_BUSINESS_INFORMATION_BASE_URL` | str | `"https://mybusinessbusinessinformation.googleapis.com/v1"` |  | yes |
| `GMB_OAUTH_SCOPES` | str | `"openid email https://www.googleapis.com/auth/business.manage"` |  | yes |
| `OAUTH_STATE_EXPIRE_MINUTES` | int | `10` |  | yes |
| `GMB_CONNECT_WEB_REDIRECT_URL` | str | `"http://localhost:3000/gmb/callback"` |  | yes |
| `GMB_CONNECT_IOS_REDIRECT_URL` | str | `"sendlo://gmb/callback"` |  | yes |
| `GMB_CONNECT_ANDROID_REDIRECT_URL` | str | `"sendlo://gmb/callback"` |  | yes |
| `TOKEN_ENCRYPTION_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `TOKEN_REFRESH_BEFORE_EXPIRY_SECONDS` | int | `300` |  | yes |
| `LOCATION_DISCOVERY_MAX_PAGES` | int | `20` |  | yes |
| `GMB_ACCOUNT_DISCOVERY_MAX_PAGES` | int | `20` |  | yes |
| `GMB_PROFILE_CONTENT_RETENTION_DAYS` | int | `30` |  | **no** |
| `GMB_PROFILE_RETENTION_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | **no** |
| `GMB_PROFILE_RETENTION_BATCH_SIZE` | int | `500` |  | **no** |
| `GMB_PROFILE_REFRESH_ENABLED` | bool | `true` |  | yes |
| `GMB_PROFILE_REFRESH_INTERVAL_DAYS` | int | `7` |  | yes |
| `GMB_PROFILE_REFRESH_FAILURE_BACKOFF_SECONDS` | int | `21600` |  | yes |
| `GMB_PROFILE_REFRESH_MIN_REMAINING_SECONDS` | int | `3600` |  | yes |
| `GMB_REVIEWS_BASE_URL` | str | `"https://mybusiness.googleapis.com/v4"` |  | yes |
| `GMB_REVIEW_SYNC_POLL_INTERVAL_SECONDS` | float | `60.0` |  | yes |
| `GMB_REVIEW_SYNC_INTERVAL_SECONDS` | float | `1800.0` |  | yes |
| `GMB_REVIEW_SYNC_JITTER_SECONDS` | float | `300.0` |  | yes |
| `GMB_REVIEW_SYNC_CONCURRENCY` | int | `5` |  | yes |
| `GMB_REVIEW_SYNC_BATCH_SIZE` | int | `50` |  | yes |
| `GMB_REVIEW_SYNC_PAGE_SIZE` | int | `50` |  | yes |
| `GMB_REVIEW_SYNC_MAX_PAGES` | int | `20` |  | yes |
| `GMB_REVIEW_SYNC_MAX_RETRIES` | int | `4` |  | yes |
| `GMB_REVIEW_SYNC_RETRY_BASE_SECONDS` | int | `5` |  | yes |
| `GMB_REVIEW_SYNC_RETRY_MAX_SECONDS` | int | `120` |  | yes |
| `GMB_REVIEW_CONTENT_RETENTION_DAYS` | int | `30` |  | yes |
| `GMB_REVIEW_DISCOVERED_QUEUE` | str | `"gmb_review_discovered_events"` |  | yes |
| `GMB_REPLY_AI_PROVIDER` | str | `"template"` |  | yes |
| `GMB_OPENAI_API_KEY` | str | *(empty)* | yes | yes |
| `GMB_GEMINI_API_KEY` | str | *(empty)* | yes | yes |
| `GMB_XAI_API_KEY` | str | *(empty)* | yes | yes |
| `GMB_REPLY_AI_PROVIDER_TIMEOUT_SECONDS` | float | `15.0` |  | yes |
| `GMB_REPLY_AI_CHAIN_TIMEOUT_SECONDS` | float | `45.0` |  | yes |
| `GMB_REPLY_AI_LOCK_TTL_MARGIN_SECONDS` | int | `40` |  | yes |
| `GMB_REPLY_AI_MAX_OUTPUT_TOKENS` | int | `400` |  | yes |
| `GMB_REPLY_AI_OUTPUT_MAX_CHARS` | int | `1500` |  | yes |
| `GMB_REPLY_AI_MAX_ATTEMPTS_PER_REVIEW` | int | `5` |  | yes |
| `GMB_REPLY_AUTOMATION_POLL_INTERVAL_SECONDS` | float | `60.0` |  | **no** |
| `GMB_REPLY_AUTOMATION_BATCH_SIZE` | int | `50` |  | **no** |
| `GMB_REPLY_AUTOMATION_CONCURRENCY` | int | `5` |  | **no** |
| `GMB_REPLY_AUTOMATION_PER_LOCATION_MAX_PER_CYCLE` | int | `10` |  | **no** |
| `GMB_REPLY_AUTOMATION_MAX_ATTEMPTS_PER_REVIEW` | int | `3` |  | **no** |
| `GMB_REPLY_WRITE_404_RECOVERY_DELAY_SECONDS` | float | `3.0` |  | **no** |
| `GMB_POST_AI_PROVIDER` | str | `"template"` |  | yes |
| `GMB_POST_AI_PROVIDER_TIMEOUT_SECONDS` | float | `15.0` |  | yes |
| `GMB_POST_AI_CHAIN_TIMEOUT_SECONDS` | float | `45.0` |  | yes |
| `GMB_POST_AI_MAX_OUTPUT_TOKENS` | int | `700` |  | yes |
| `GMB_POST_AI_OUTPUT_MAX_CHARS` | int | `1500` |  | yes |
| `GMB_POST_UNRELATED_TOPIC_BLOCK_DAYS` | int | `30` |  | **no** |
| `GMB_POST_IMAGE_MODE` | str | `"off"` |  | **no** |
| `GMB_POST_IMAGE_PROVIDER_TIMEOUT_SECONDS` | float | `60.0` |  | **no** |
| `GMB_POST_IMAGE_CHAIN_TIMEOUT_SECONDS` | float | `90.0` |  | **no** |
| `GMB_POST_IMAGE_MAX_SOURCE_BYTES` | int | `10485760` |  | **no** |
| `GMB_POST_IMAGE_MAX_BYTES` | int | `5242880` |  | **no** |
| `GMB_POST_IMAGE_MIN_DIMENSION` | int | `400` |  | **no** |
| `GMB_POST_IMAGE_MAX_DIMENSION` | int | `4096` |  | **no** |
| `GMB_POST_IMAGE_TARGET_WIDTH` | int | `1200` |  | **no** |
| `GMB_POST_IMAGE_JPEG_QUALITY` | int | `88` |  | **no** |
| `GMB_POST_IMAGE_LOGO_MAX_BYTES` | int | `2097152` |  | **no** |
| `GMB_POST_IMAGE_RETENTION_DAYS` | int | `90` |  | **no** |
| `GMB_POST_IMAGE_STALE_PENDING_SECONDS` | int | `600` |  | **no** |
| `GMB_POST_IMAGE_MAX_ATTEMPTS` | int | `2` |  | **no** |
| `GMB_POST_IMAGE_JOB_MAX_AGE_SECONDS` | int | `86400` |  | **no** |
| `GMB_POST_IMAGE_JOB_BATCH_SIZE` | int | `10` |  | **no** |
| `GMB_POST_IMAGE_JOB_CONCURRENCY` | int | `2` |  | **no** |
| `MINIO_ENDPOINT` | str | `"minio:9000"` |  | **no** |
| `MINIO_ACCESS_KEY` | str | *(placeholder — must be set)* | yes | **no** |
| `MINIO_SECRET_KEY` | str | *(placeholder — must be set)* | yes | **no** |
| `MINIO_SECURE` | bool | `false` |  | **no** |
| `MINIO_GMB_POST_IMAGES_BUCKET` | str | `"gmb-post-images"` |  | **no** |
| `GMB_POST_IMAGE_PUBLIC_BASE_URL` | str | `"http://localhost/gmb-post-images"` |  | **no** |
| `MINIO_GMB_LOGOS_BUCKET` | str | `"gmb-logos"` |  | **no** |
| `GMB_LOGO_UPLOAD_MAX_BYTES` | int | `5242880` |  | **no** |
| `GMB_LOGO_MAX_INPUT_DIMENSION` | int | `4096` |  | **no** |
| `GMB_LOGO_MAX_DIMENSION` | int | `512` |  | **no** |
| `GMB_LOGO_MIN_DIMENSION` | int | `16` |  | **no** |
| `GMB_LOGO_UPLOAD_RATE_LIMIT_PER_HOUR` | int | `20` |  | **no** |
| `GMB_LOCATION_PHOTOS_ENABLED` | bool | `false` |  | yes |
| `MINIO_GMB_LOCATION_PHOTOS_BUCKET` | str | `"gmb-location-photos"` |  | yes |
| `GMB_LOCATION_PHOTO_MAX_FILES_PER_BATCH` | int | `10` |  | yes |
| `GMB_LOCATION_PHOTO_UPLOAD_MAX_BYTES` | int | `15728640` |  | yes |
| `GMB_LOCATION_PHOTO_MAX_INPUT_DIMENSION` | int | `10000` |  | yes |
| `GMB_LOCATION_PHOTO_MAX_DIMENSION` | int | `3072` |  | yes |
| `GMB_LOCATION_PHOTO_MIN_DIMENSION` | int | `250` |  | yes |
| `GMB_LOCATION_PHOTO_MIN_BYTES` | int | `10240` |  | yes |
| `GMB_LOCATION_PHOTO_MAX_BYTES` | int | `5242880` |  | yes |
| `GMB_LOCATION_PHOTO_UPLOAD_RATE_LIMIT_PER_HOUR` | int | `30` |  | yes |
| `GMB_IMAGE_PROCESSING_CONCURRENCY` | int | `2` | 1–16. Threads per gmb-service API process that decode uploaded photos and logos (audit PH-05); a request waits for a free one before reading its image | yes |
| `GMB_MEDIA_UPLOAD_BASE_URL` | str | `"https://mybusiness.googleapis.com/upload/v1/media"` |  | yes |
| `GMB_MEDIA_UPLOAD_TIMEOUT_SECONDS` | float | `60.0` |  | yes |
| `GMB_LOCATION_PHOTO_POLL_INTERVAL_SECONDS` | float | `10.0` |  | yes |
| `GMB_LOCATION_PHOTO_BATCH_SIZE` | int | `10` |  | yes |
| `GMB_LOCATION_PHOTO_CONCURRENCY` | int | `2` |  | yes |
| `GMB_LOCATION_PHOTO_CLAIM_TTL_SECONDS` | int | `300` |  | yes |
| `GMB_LOCATION_PHOTO_MAX_ATTEMPTS` | int | `3` |  | yes |
| `GMB_LOCATION_PHOTO_RETRY_BASE_SECONDS` | int | `60` |  | yes |
| `GMB_LOCATION_PHOTO_SYNC_MAX_PAGES` | int | `10` |  | yes |
| `GMB_LOCATION_PHOTO_LOCAL_RETENTION_DAYS` | int | `30` |  | yes |
| `GMB_OWNER_SERVICES_MAX_PER_LOCATION` | int | `100` |  | **no** |
| `GMB_OWNER_SERVICES_WRITE_RATE_LIMIT_PER_MINUTE` | int | `30` |  | **no** |
| `GMB_POST_PUBLISH_LOCK_TTL_MARGIN_SECONDS` | int | `40` |  | **no** |
| `GMB_POST_CONTENT_RETENTION_DAYS` | int | `30` |  | **no** |
| `GMB_POST_RETENTION_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | **no** |
| `GMB_POST_RETENTION_BATCH_SIZE` | int | `500` |  | **no** |
| `GMB_POST_SCHEDULE_MIN_LEAD_SECONDS` | int | `300` |  | **no** |
| `GMB_POST_SCHEDULE_MAX_WINDOW_DAYS` | int | `30` |  | **no** |
| `GMB_POST_SCHEDULE_LOCATION_EXPIRY_MARGIN_SECONDS` | int | `3600` |  | **no** |
| `GMB_POST_SCHEDULE_IMAGE_EXPIRY_MARGIN_SECONDS` | int | `3600` |  | **no** |
| `GMB_POST_SCHEDULE_POLL_INTERVAL_SECONDS` | float | `20.0` |  | **no** |
| `GMB_POST_SCHEDULE_BATCH_SIZE` | int | `50` |  | **no** |
| `GMB_POST_SCHEDULE_CONCURRENCY` | int | `5` |  | **no** |
| `GMB_POST_SCHEDULE_PER_LOCATION_MAX_PER_CYCLE` | int | `2` |  | **no** |
| `GMB_POST_SCHEDULE_CLAIM_TTL_SECONDS` | int | `600` |  | **no** |
| `GMB_POST_SCHEDULE_OVERDUE_GRACE_SECONDS` | int | `900` |  | **no** |
| `GMB_POST_SCHEDULE_MAX_CLAIM_ATTEMPTS` | int | `3` |  | **no** |
| `GMB_EVENT_OUTBOX_BATCH_SIZE` | int | `100` |  | yes |
| `GMB_EVENT_OUTBOX_POLL_INTERVAL_SECONDS` | float | `2.0` |  | yes |
| `GMB_EVENT_OUTBOX_MAX_PUBLISH_ATTEMPTS` | int | `10` |  | yes |
| `GMB_EVENT_OUTBOX_RETENTION_DAYS` | int | `7` |  | yes |
| `GMB_POST_SERIES_HORIZON_DAYS` | int | `7` |  | **no** |
| `GMB_POST_AUTO_APPROVAL_ENABLED` | bool | `false` |  | yes |
| `GMB_POST_VERIFY_MIN_AGE_SECONDS` | int | `300` |  | **no** |
| `GMB_POST_VERIFY_WINDOW_BEFORE_SECONDS` | int | `120` |  | **no** |
| `GMB_POST_VERIFY_WINDOW_AFTER_SECONDS` | int | `300` |  | **no** |
| `GMB_POST_VERIFY_MAX_PAGES` | int | `5` |  | **no** |
| `GMB_POST_VERIFY_PAGE_SIZE` | int | `100` |  | **no** |
| `GMB_POST_MARK_NOT_PUBLISHED_WINDOW_SECONDS` | int | `600` |  | **no** |
| `GMB_POST_SERIES_MIN_GENERATION_LEAD_SECONDS` | int | `7200` |  | **no** |
| `GMB_POST_SERIES_MAX_OPEN_OCCURRENCES` | int | `8` |  | **no** |
| `GMB_POST_SERIES_MAX_AWAITING_APPROVAL` | int | `7` |  | **no** |
| `GMB_POST_SERIES_ACTIVE_LIMIT_PER_LOCATION` | int | `3` |  | **no** |
| `GMB_POST_SERIES_BREAKER_THRESHOLD` | int | `3` |  | **no** |
| `GMB_POST_SERIES_POLL_INTERVAL_SECONDS` | float | `30.0` |  | **no** |
| `GMB_POST_SERIES_BATCH_SIZE` | int | `50` |  | **no** |
| `GMB_POST_SERIES_GENERATION_CONCURRENCY` | int | `2` |  | **no** |
| `GMB_POST_SERIES_PER_LOCATION_GENERATION_CAP` | int | `1` |  | **no** |
| `GMB_POST_SERIES_GENERATION_MAX_ATTEMPTS` | int | `3` |  | **no** |
| `GMB_POST_SERIES_GENERATION_RETRY_DELAY_SECONDS` | int | `1800` |  | **no** |
| `GMB_POST_SERIES_CLAIM_TTL_SECONDS` | int | `900` |  | **no** |
| `GMB_POST_SERIES_RESCAN_SECONDS` | int | `600` |  | **no** |
| `GMB_AUDIT_POLL_INTERVAL_SECONDS` | float | `5.0` |  | yes |
| `GMB_AUDIT_BATCH_SIZE` | int | `10` |  | yes |
| `GMB_AUDIT_CONCURRENCY` | int | `2` |  | yes |
| `GMB_AUDIT_CLAIM_TTL_SECONDS` | int | `900` |  | yes |
| `GMB_AUDIT_MAX_ATTEMPTS` | int | `3` |  | yes |
| `GMB_AUDIT_CREATE_RATE_LIMIT_PER_MINUTE` | int | `5` |  | yes |
| `GMB_AUDIT_REVIEW_MAX_PAGES` | int | `10` |  | yes |
| `GMB_AUDIT_POST_MAX_PAGES` | int | `5` |  | yes |
| `GMB_AUDIT_MEDIA_MAX_PAGES` | int | `3` |  | yes |
| `GMB_AUDIT_PERFORMANCE_ENABLED` | bool | `false` |  | yes |
| `GMB_PERFORMANCE_BASE_URL` | str | `"https://businessprofileperformance.googleapis.com/v1"` |  | **no** |
| `GMB_ANALYTICS_ENABLED` | bool | `false` | See §4 | yes |
| `GMB_PERFORMANCE_RETENTION_DAYS` | int | `29` | 1–30. Google allows at most 30 days of storage | yes |
| `GMB_PERFORMANCE_HISTORY_DAYS` | int | `400` | 60–540. Days requested per sync | **no** |
| `GMB_PERFORMANCE_LAG_DAYS` | int | `3` | Google has no figures for the last few days | **no** |
| `GMB_PERFORMANCE_SYNC_INTERVAL_SECONDS` | int | `86400` |  | **no** |
| `GMB_PERFORMANCE_SYNC_JITTER_SECONDS` | int | `7200` |  | **no** |
| `GMB_PERFORMANCE_KEYWORD_INTERVAL_DAYS` | int | `7` |  | **no** |
| `GMB_PERFORMANCE_KEYWORD_MAX_PAGES` | int | `5` |  | **no** |
| `GMB_PERFORMANCE_RETRY_BASE_SECONDS` | int | `900` | Doubles per failure in a row; Google’s Retry-After wins when longer | **no** |
| `GMB_PERFORMANCE_RETRY_MAX_SECONDS` | int | `21600` |  | **no** |
| `GMB_PERFORMANCE_POLL_INTERVAL_SECONDS` | float | `60.0` |  | **no** |
| `GMB_PERFORMANCE_BATCH_SIZE` | int | `50` |  | **no** |
| `GMB_PERFORMANCE_CONCURRENCY` | int | `3` |  | **no** |
| `GMB_PERFORMANCE_CLAIM_TTL_SECONDS` | int | `600` |  | **no** |
| `GMB_ANALYTICS_RATE_LIMIT_PER_MINUTE` | int | `120` | Requests per user to `/gmb/analytics/*` | **no** |
| `GMB_AUDIT_VERIFICATION_ENABLED` | bool | `true` |  | **no** |
| `GMB_VERIFICATIONS_BASE_URL` | str | `"https://mybusinessverifications.googleapis.com/v1"` |  | **no** |
| `GMB_AUDIT_PLACE_ACTIONS_ENABLED` | bool | `true` |  | **no** |
| `GMB_PLACE_ACTIONS_BASE_URL` | str | `"https://mybusinessplaceactions.googleapis.com/v1"` |  | **no** |
| `GMB_AUDIT_KEYWORD_MAX_PAGES` | int | `3` |  | **no** |
| `GMB_AUDIT_EVIDENCE_RETENTION_DAYS` | int | `30` |  | yes |
| `GMB_AUDIT_RESULT_RETENTION_DAYS` | int | `30` |  | yes |
| `GMB_AUDIT_AI_PROVIDER` | str | `"template"` |  | yes |
| `GMB_AUDIT_AI_PROVIDER_TIMEOUT_SECONDS` | float | `60.0` |  | yes |
| `GMB_AUDIT_AI_CHAIN_TIMEOUT_SECONDS` | float | `120.0` |  | yes |
| `GMB_AUDIT_AI_MAX_OUTPUT_TOKENS` | int | `4000` |  | yes |
| `GMB_AUDIT_SCHEDULES_ENABLED` | bool | `false` |  | yes |
| `GMB_AUDIT_SCHEDULE_MAX_PER_USER` | int | `10` |  | yes |
| `GMB_AUDIT_SCHEDULE_BREAKER_THRESHOLD` | int | `3` |  | yes |
| `GMB_AUDIT_SCHEDULE_BATCH_SIZE` | int | `20` |  | yes |
| `GMB_AUDIT_FOLLOWUP_BATCH_SIZE` | int | `50` |  | yes |
| `GOOGLE_PLACES_API_KEY` | SecretStr | *(empty)* | yes | yes |
| `GMB_PLACES_ENABLED` | bool | `false` |  | yes |
| `GMB_PLACES_BASE_URL` | str | `"https://places.googleapis.com/v1"` |  | yes |
| `GMB_PLACES_TIMEOUT_SECONDS` | float | `10.0` |  | yes |
| `GMB_PLACES_DAILY_REQUEST_BUDGET` | int | `100` |  | yes |
| `GMB_FIX_ENABLED` | bool | `false` |  | yes |
| `GMB_SERVICES_FIX_ENABLED` | bool | `false` |  | yes |
| `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH` | int | `20` |  | yes |
| `GMB_FIX_CONTENT_RETENTION_DAYS` | int | `30` |  | yes |
| `GMB_FIX_METADATA_RETENTION_DAYS` | int | `365` |  | yes |
| `GMB_FIX_PROPOSAL_MAX_AGE_DAYS` | int | `7` |  | yes |
| `GMB_FIX_MAX_ATTEMPTS` | int | `3` |  | yes |
| `GMB_FIX_AI_PROVIDER` | str | `"template"` |  | yes |
| `GMB_FIX_AI_PROVIDER_TIMEOUT_SECONDS` | float | `30.0` |  | no |
| `GMB_FIX_AI_CHAIN_TIMEOUT_SECONDS` | float | `60.0` |  | no |
| `GMB_FIX_AI_MAX_OUTPUT_TOKENS` | int | `800` |  | no |
| `GMB_FIX_EDITS_PER_MINUTE_PER_LOCATION` | int | `6` |  | yes |
| `GMB_FIX_POLL_INTERVAL_SECONDS` | float | `10.0` |  | no |
| `GMB_FIX_BATCH_SIZE` | int | `10` |  | no |
| `GMB_FIX_CLAIM_TTL_SECONDS` | int | `300` |  | no |
| `GMB_FIX_GENERATION_TIMEOUT_SECONDS` | int | `600` |  | no |
| `GMB_FIX_PENDING_RECHECK_DAYS` | int | `30` |  | no |
| `GMB_FIX_CREATE_RATE_LIMIT_PER_MINUTE` | int | `10` |  | no |
| `REVIEW_SERVICE_URL` | str | `"http://review-service:8000"` |  | yes |
| `REVIEW_SERVICE_CALL_TIMEOUT_SECONDS` | float | `10.0` |  | yes |
| `REVIEW_SERVICE_CONFIG_CACHE_TTL_SECONDS` | float | `60.0` |  | yes |
| `REVIEW_SERVICE_CONFIG_MAX_STALE_SECONDS` | float | `300.0` |  | yes |
| `REVIEW_SERVICE_CONFIG_REFRESH_FAILURE_COOLDOWN_SECONDS` | float | `5.0` |  | yes |

### `instagram-service` — 41 service-specific settings (17 absent from `.env.example`)

Source: [`instagram-service/app/core/config.py`](../../instagram-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"instagram-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"instagram"` |  | yes |
| `META_APP_ID` | str | `""` |  | yes |
| `META_APP_SECRET` | str | *(empty)* | yes | yes |
| `META_REDIRECT_URI` | str | `"http://localhost:8002/api/v1/oauth/callback"` |  | yes |
| `META_OAUTH_DIALOG_BASE_URL` | str | `"https://www.instagram.com/oauth/authorize"` |  | yes |
| `META_TOKEN_EXCHANGE_BASE_URL` | str | `"https://api.instagram.com"` |  | yes |
| `META_GRAPH_API_BASE_URL` ([version and rollback](runbook.md#512-instagram-graph-api-version)) | str | `"https://graph.instagram.com/v25.0"` |  | yes |
| `META_GRAPH_API_HOST` | str | `"https://graph.instagram.com"` |  | yes |
| `META_OAUTH_SCOPES` | str | `"instagram_business_basic,instagram_business_manage_messages,instag…` |  | yes |
| `META_WEBHOOK_FIELDS` | str | `"comments,messages,messaging_postbacks"` |  | yes |
| `OAUTH_STATE_EXPIRE_MINUTES` | int | `10` |  | yes |
| `INSTAGRAM_CONNECT_WEB_REDIRECT_URL` | str | `"http://localhost:3000/instagram/callback"` |  | yes |
| `INSTAGRAM_CONNECT_IOS_REDIRECT_URL` | str | `"sendlo://instagram/callback"` |  | yes |
| `INSTAGRAM_CONNECT_ANDROID_REDIRECT_URL` | str | `"sendlo://instagram/callback"` |  | yes |
| `TOKEN_REFRESH_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | yes |
| `TOKEN_REFRESH_BEFORE_EXPIRY_DAYS` | int | `10` |  | yes |
| `TOKEN_REFRESH_RETRY_BASE_SECONDS` | int | `1800` |  | yes |
| `TOKEN_REFRESH_RETRY_MAX_SECONDS` | int | `21600` |  | yes |
| `TOKEN_REFRESH_MAX_ATTEMPTS` | int | `8` |  | yes |
| `PROFILE_REFRESH_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | yes |
| `PROFILE_REFRESH_INTERVAL_HOURS` | int | `24` |  | yes |
| `MEDIA_URL_REFRESH_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | yes |
| `MEDIA_URL_REFRESH_INTERVAL_HOURS` | int | `20` |  | yes |
| `MEDIA_URL_REFRESH_BATCH_SIZE` | int | `50` |  | yes |
| `MEDIA_URL_REFRESH_FAILURE_RETRY_MINUTES` | int | `30` |  | yes |
| `TOKEN_ENCRYPTION_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `MESSAGING_WINDOW_HOURS` | int | `168` |  | **no** |
| `META_RATE_LIMIT_PER_APP_PER_HOUR` | int | `1000` |  | **no** |
| `META_RATE_LIMIT_PER_PAGE_PER_HOUR` | int | `200` |  | **no** |
| `META_RATE_LIMIT_PER_CREATOR_PER_HOUR` | int | `200` |  | **no** |
| `DELIVERY_POLL_INTERVAL_SECONDS` | float | `2.0` |  | **no** |
| `DELIVERY_BATCH_SIZE` | int | `50` |  | **no** |
| `DELIVERY_MAX_ATTEMPTS` | int | `8` |  | **no** |
| `AUTOMATION_MATCHED_QUEUE` | str | `"automation_matched_events"` |  | **no** |
| `WORKFLOW_PUBLISHED_QUEUE` | str | `"workflow_published_events"` |  | **no** |
| `WORKFLOW_POLL_INTERVAL_SECONDS` | float | `2.0` |  | **no** |
| `WORKFLOW_BATCH_SIZE` | int | `50` |  | **no** |
| `WORKFLOW_INTERACTION_QUEUE` | str | `"workflow_interaction_events"` |  | **no** |
| `WATERMARK_EVENTS_QUEUE` | str | `"watermark_events"` |  | **no** |
| `FOLLOW_GATE_RATE_LIMIT_PER_RECIPIENT_PER_HOUR` | int | `10` |  | **no** |
| `FOLLOW_GATE_RATE_LIMIT_PER_ACCOUNT_PER_HOUR` | int | `500` |  | **no** |
| `FOLLOW_GATE_DEFAULT_MAX_RETRIES` | int | `5` |  | **no** |
| `FOLLOW_GATE_DEFAULT_TIMEOUT_HOURS` | int | `24` |  | **no** |

### `notification-service` — 61 service-specific settings (1 absent from `.env.example`)

Source: [`notification-service/app/core/config.py`](../../notification-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"notification-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"notification"` |  | yes |
| `DEFAULT_PAGE_SIZE` | int | `25` |  | yes |
| `MAX_PAGE_SIZE` | int | `100` |  | yes |
| `NOTIFICATION_EVENTS_QUEUE` | str | `"notification_events"` |  | yes |
| `NOTIFICATION_SCHEDULED_POLL_INTERVAL_SECONDS` | int | `900` |  | yes |
| `NOTIFICATION_DISPATCH_POLL_INTERVAL_SECONDS` | int | `15` |  | yes |
| `NOTIFICATION_DISPATCH_BATCH_SIZE` | int | `50` |  | yes |
| `NOTIFICATION_RETRY_BACKOFF_SECONDS` | list[int] | `[0, 60, 300, 1800, 7200]` |  | yes |
| `SMTP_HOST` | str | `"localhost"` |  | yes |
| `SMTP_PORT` | int | `587` |  | yes |
| `SMTP_USERNAME` | str | `""` |  | yes |
| `SMTP_PASSWORD` | str | *(empty)* | yes | yes |
| `SMTP_FROM_EMAIL` | str | `"notifications@sendlo.app"` |  | yes |
| `SMTP_USE_TLS` | bool | `true` |  | yes |
| `FRONTEND_BASE_URL` | str | `"https://app.sendlo.app"` |  | yes |
| `AUTH_SERVICE_URL` | str | `"http://auth-service:8000"` |  | yes |
| `SERVICE_CALL_TIMEOUT_SECONDS` | float | `10.0` |  | **no** |
| `APNS_KEY_ID` | str | `""` |  | yes |
| `APNS_TEAM_ID` | str | `""` |  | yes |
| `APNS_AUTH_KEY_CONTENT` | str | *(empty)* | yes | yes |
| `APNS_BUNDLE_ID` | str | `""` |  | yes |
| `APNS_USE_SANDBOX` | bool | `true` |  | yes |
| `FCM_PROJECT_ID` | str | `""` |  | yes |
| `FCM_SERVICE_ACCOUNT_JSON` | str | *(empty)* | yes | yes |
| `VAPID_PUBLIC_KEY` | str | `""` |  | yes |
| `VAPID_PRIVATE_KEY` | str | *(empty)* | yes | yes |
| `VAPID_SUBJECT` | str | `""` |  | yes |
| `NOTIFICATIONS_PUSH_ENABLED` | bool | `false` |  | yes |
| `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` | bool | `false` |  | yes |
| `PAYMENT_SERVICE_URL` | str | `"http://payment-service:8000"` |  | yes |
| `USAGE_SERVICE_URL` | str | `"http://usage-service:8000"` |  | yes |
| `INSTAGRAM_SERVICE_URL` | str | `"http://instagram-service:8000"` |  | yes |
| `SUBSCRIPTION_EXPIRING_SOON_WINDOW_DAYS` | int | `3` |  | yes |
| `INSTAGRAM_TOKEN_EXPIRING_SOON_WINDOW_DAYS` | int | `3` |  | yes |
| `USAGE_THRESHOLD_PERCENT` | float | `80.0` |  | yes |
| `NOTIFICATION_CAMPAIGN_POLL_INTERVAL_SECONDS` | int | `15` |  | yes |
| `NOTIFICATION_CAMPAIGN_BATCH_SIZE` | int | `500` |  | yes |
| `APNS_PROVIDER_TOKEN_TTL_SECONDS` | int | `3000` |  | yes |
| `FCM_ANDROID_CHANNEL_ID` | str | `"sendlo_default"` |  | yes |
| `FCM_ANDROID_PRIORITY` | `high`/`normal` | `"high"` |  | yes |
| `NOTIFICATION_MAX_DEVICES_PER_USER` | int | `10` |  | yes |
| `NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE` | int | `10` |  | yes |
| `NOTIFICATION_EMAIL_LINK_EXTRA_ORIGINS` | str (comma-separated) | `""` |  | yes |
| `NOTIFICATION_RETENTION_ENABLED` | bool | `false` |  | yes |
| `NOTIFICATION_RETENTION_DRY_RUN` | bool | `true` |  | yes |
| `NOTIFICATION_RETENTION_READ_IN_APP_DAYS` | int | `180` |  | yes |
| `NOTIFICATION_RETENTION_UNREAD_IN_APP_DAYS` | int | `365` |  | yes |
| `NOTIFICATION_RETENTION_DELIVERY_DAYS` | int | `90` |  | yes |
| `NOTIFICATION_RETENTION_BATCH_SIZE` | int | `500` |  | yes |
| `NOTIFICATION_RETENTION_MAX_BATCHES_PER_TICK` | int | `20` |  | yes |
| `NOTIFICATION_RETENTION_POLL_INTERVAL_SECONDS` | int | `3600` |  | yes |
| `NOTIFICATIONS_REALTIME_ENABLED` | bool | `false` |  | yes |
| `NOTIFICATIONS_REALTIME_TICKET_TTL_SECONDS` | int (5–120) | `30` |  | yes |
| `NOTIFICATIONS_REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | int (1–600) | `20` |  | yes |
| `NOTIFICATIONS_REALTIME_HEARTBEAT_SECONDS` | int (5–120) | `25` |  | yes |
| `NOTIFICATIONS_REALTIME_MAX_CONNECTION_SECONDS` | int (60–3500) | `3300` |  | yes |
| `NOTIFICATIONS_REALTIME_MAX_CONNECTIONS_PER_USER` | int (1–50) | `5` |  | yes |
| `NOTIFICATIONS_REALTIME_SEND_TIMEOUT_SECONDS` | float | `10.0` |  | yes |
| `NOTIFICATIONS_REALTIME_PUBLISH_TIMEOUT_SECONDS` | float | `1.0` |  | yes |
| `NOTIFICATIONS_REALTIME_PUBLISH_COOLDOWN_SECONDS` | float | `30.0` |  | yes |

### `payment-service` — 19 service-specific settings (2 absent from `.env.example`)

Source: [`payment-service/app/core/config.py`](../../payment-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"payment-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"payment"` |  | yes |
| `RAZORPAY_KEY_ID` | str | `""` |  | yes |
| `RAZORPAY_KEY_SECRET` | str | *(empty)* | yes | yes |
| `RAZORPAY_WEBHOOK_SECRET` | str | *(empty)* | yes | yes |
| `RAZORPAY_BASE_URL` | str | `"https://api.razorpay.com/v1"` |  | yes |
| `SUBSCRIPTION_TOTAL_COUNT` | int | `1200` |  | yes |
| `CHECKOUT_IDEMPOTENCY_TTL_SECONDS` | int | `86400` |  | yes |
| `CHECKOUT_LOCK_TTL_SECONDS` | int | `60` |  | yes |
| `CHECKOUT_RATE_LIMIT_PER_MINUTE` | int | `10` |  | yes |
| `OUTBOX_POLL_INTERVAL_SECONDS` | float | `2.0` |  | yes |
| `OUTBOX_BATCH_SIZE` | int | `50` |  | yes |
| `OUTBOX_MAX_PUBLISH_ATTEMPTS` | int | `8` |  | yes |
| `SUBSCRIPTION_WORKER_POLL_INTERVAL_SECONDS` | float | `300.0` |  | yes |
| `SUBSCRIPTION_RECONCILE_GRACE_MINUTES` | int | `60` |  | yes |
| `SUBSCRIPTION_GRACE_PERIOD_DAYS` | int | `3` |  | yes |
| `MANUAL_CHECKOUT_ABANDON_MINUTES` | int | `60` |  | yes |
| `FREE_TIER_LIMITS` | dict | `{"accounts": 1, "automations": 3, "workflow_steps": 5, "message_tem…` |  | **no** |
| `FREE_TIER_FEATURES` | dict | `{"instagram": {"enabled": true, "interactive_buttons": true, "publi…` |  | **no** |

### `review-service` — 70 service-specific settings (0 absent from `.env.example`)

Source: [`review-service/app/core/config.py`](../../review-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"review-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"review"` |  | yes |
| `REVIEW_PUBLIC_BASE_URL` | str | `"https://sendlo.one"` |  | yes |
| `REVIEW_SESSION_TTL_HOURS` | int | `24` |  | yes |
| `REVIEW_IP_HASH_SALT` | str | *(placeholder — must be set)* | yes | yes |
| `REVIEW_PUBLIC_LANDING_RATE_LIMIT` | int | `120` |  | yes |
| `REVIEW_SESSION_CREATE_RATE_LIMIT` | int | `30` |  | yes |
| `REVIEW_RATING_RATE_LIMIT` | int | `60` |  | yes |
| `REVIEW_SESSION_READ_RATE_LIMIT` | int | `120` |  | yes |
| `REVIEW_QUESTIONNAIRE_RATE_LIMIT` | int | `120` |  | yes |
| `REVIEW_MAX_SERVICES_PER_SESSION` | int | `20` |  | yes |
| `REVIEW_ANSWER_TEXT_MAX_LENGTH` | int | `4000` |  | yes |
| `REVIEW_CAMPAIGN_SETTINGS_MAX_BYTES` | int | `8000` |  | yes |
| `REVIEW_PRIVATE_FEEDBACK_MAX_LENGTH` | int | `4000` |  | yes |
| `REVIEW_WORDS_MAX_LENGTH` | int | `5000` |  | yes |
| `REVIEW_COMPLETION_RATE_LIMIT` | int | `60` |  | yes |
| `REVIEW_AI_TIMEOUT_SECONDS` | float | `30.0` |  | yes |
| `REVIEW_AI_PROVIDER_TIMEOUT_SECONDS` | float | `15.0` |  | yes |
| `REVIEW_AI_CHAIN_TIMEOUT_SECONDS` | float | `45.0` |  | yes |
| `REVIEW_AI_LOCK_TTL_MARGIN_SECONDS` | int | `40` |  | yes |
| `REVIEW_AI_MAX_OUTPUT_TOKENS` | int | `600` |  | yes |
| `REVIEW_AI_OUTPUT_MAX_CHARS` | int | `1200` |  | yes |
| `REVIEW_AI_CONTEXT_MAX_CHARS` | int | `8000` |  | yes |
| `REVIEW_AI_FIELD_MAX_CHARS` | int | `2000` |  | yes |
| `REVIEW_AI_MIN_INPUT_OVERLAP_RATIO` | float | `0.35` |  | yes |
| `REVIEW_AI_MAX_GENERATIONS_PER_SESSION` | int | `3` |  | yes |
| `REVIEW_AI_MAX_ATTEMPTS_PER_SESSION` | int | `10` |  | yes |
| `REVIEW_GENERATION_RATE_LIMIT` | int | `10` |  | yes |
| `REVIEW_GENERATION_SESSION_RATE_LIMIT` | int | `3` |  | yes |
| `REVIEW_GENERATION_SESSION_RATE_WINDOW_SECONDS` | int | `300` |  | yes |
| `REVIEW_EDIT_MAX_LENGTH` | int | `1500` |  | yes |
| `REVIEW_HANDOFF_RATE_LIMIT` | int | `30` |  | yes |
| `REVIEW_ANALYTICS_MAX_RANGE_DAYS` | int | `366` |  | yes |
| `GMB_SERVICE_URL` | str | `"http://gmb-service:8000"` | Task 16: asks whether a Google location belongs to the owner before a link is saved. Uses `ADMIN_SERVICE_CREDENTIAL` | yes |
| `GMB_SERVICE_TIMEOUT_SECONDS` | float | `5.0` |  | yes |
| `REVIEW_INBOX_DEFAULT_PAGE_SIZE` | int | `25` |  | yes |
| `REVIEW_INBOX_MAX_PAGE_SIZE` | int | `100` |  | yes |
| `REVIEW_RETENTION_REDACT_AFTER_DAYS` | int | `90` |  | yes |
| `REVIEW_RETENTION_OUTBOX_PUBLISHED_AFTER_DAYS` | int | `14` |  | yes |
| `REVIEW_RETENTION_GENERATION_ATTEMPTS_AFTER_DAYS` | int | `90` |  | yes |
| `REVIEW_RETENTION_BATCH_SIZE` | int | `500` |  | yes |
| `REVIEW_RETENTION_MAX_BATCHES_PER_TICK` | int | `50` |  | yes |
| `REVIEW_RETENTION_POLL_INTERVAL_SECONDS` | float | `3600.0` |  | yes |
| `REVIEW_AI_PROVIDER_ZERO_RETENTION` | bool | `false` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_PROVIDER` | str | `"template"` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_MAX_QUESTIONS` | int | `12` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_TIMEOUT_SECONDS` | float | `30.0` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_PROVIDER_TIMEOUT_SECONDS` | float | `15.0` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_CHAIN_TIMEOUT_SECONDS` | float | `45.0` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_MAX_OUTPUT_TOKENS` | int | `3000` |  | yes |
| `REVIEW_QUESTIONNAIRE_AI_CONTEXT_MAX_CHARS` | int | `8000` |  | yes |
| `REVIEW_OUTBOX_BATCH_SIZE` | int | `100` |  | yes |
| `REVIEW_OUTBOX_POLL_INTERVAL_SECONDS` | float | `2.0` |  | yes |
| `REVIEW_OUTBOX_MAX_PUBLISH_ATTEMPTS` | int | `10` |  | yes |
| `REVIEW_OUTBOX_FAILED_ALERT_THRESHOLD` | int | `5` |  | yes |
| `REVIEW_OUTBOX_STALE_PENDING_SECONDS` | int | `21600` |  | yes |
| `REVIEW_AI_PROVIDER` | str | `"none"` |  | yes |
| `REVIEW_AI_MODEL` | str | `""` |  | yes |
| `REVIEW_AI_API_KEY` | str | *(empty)* | yes | yes |
| `REVIEW_OPENAI_API_KEY` | str | *(empty)* | yes | yes |
| `REVIEW_GEMINI_API_KEY` | str | *(empty)* | yes | yes |
| `REVIEW_XAI_API_KEY` | str | *(empty)* | yes | yes |
| `MINIO_ENDPOINT` | str | `"minio:9000"` |  | yes |
| `MINIO_ACCESS_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `MINIO_SECRET_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `MINIO_SECURE` | bool | `false` |  | yes |
| `MINIO_BUSINESS_IMAGES_BUCKET` | str | `"business-images"` |  | yes |
| `BUSINESS_IMAGE_PUBLIC_BASE_URL` | str | `"http://localhost/business-images"` |  | yes |
| `BUSINESS_IMAGE_MAX_BYTES` | int | `8388608` |  | yes |
| `BUSINESS_WELCOME_IMAGE_MAX_DIMENSION` | int | `1920` |  | yes |
| `BUSINESS_LOGO_MAX_DIMENSION` | int | `1024` |  | yes |
| `BUSINESS_IMAGE_RATE_LIMIT_PER_HOUR` | int | `20` |  | yes |

### `usage-service` — 5 service-specific settings (1 absent from `.env.example`)

Source: [`usage-service/app/core/config.py`](../../usage-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"usage-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"usage"` |  | yes |
| `DEFAULT_PAGE_SIZE` | int | `25` |  | yes |
| `MAX_PAGE_SIZE` | int | `100` |  | yes |
| `USAGE_EVENTS_QUEUE` | str | `"usage_events"` |  | **no** |

### `webhook-service` — 10 service-specific settings (0 absent from `.env.example`)

Source: [`webhook-service/app/core/config.py`](../../webhook-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"webhook-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"webhook"` |  | yes |
| `META_VERIFY_TOKEN` | str | *(placeholder — must be set)* | yes | yes |
| `META_APP_SECRET` | str | *(empty)* | yes | yes |
| `COMMENT_EVENTS_QUEUE` | str | `"comment_events"` |  | yes |
| `OUTBOX_POLL_INTERVAL_SECONDS` | float | `2.0` |  | yes |
| `OUTBOX_BATCH_SIZE` | int | `50` |  | yes |
| `OUTBOX_MAX_PUBLISH_ATTEMPTS` | int | `8` |  | yes |
| `OUTBOX_HELD_RELEASE_BATCH_SIZE` | int | `50` |  | yes |
| `WHATSAPP_HELD_RETENTION_DAYS` | int (1–90) | `90` |  | yes |

### `whatsapp-service` — 18 service-specific settings (1 absent from `.env.example`)

Source: [`whatsapp-service/app/core/config.py`](../../whatsapp-service/app/core/config.py) (each field's comment there explains what it controls).

| Variable | Type | Code default | Secret | In `.env.example` |
|---|---|---|---|---|
| `SERVICE_NAME` | str | `"whatsapp-service"` |  | yes |
| `POSTGRES_SCHEMA` | str | `"whatsapp"` |  | yes |
| `WHATSAPP_GRAPH_API_BASE_URL` ([version and rollback](runbook.md#511-whatsapp-graph-api-version)) | str | `"https://graph.facebook.com/v25.0"` |  | yes |
| `TOKEN_ENCRYPTION_KEY` | str | *(placeholder — must be set)* | yes | yes |
| `META_APP_ID` | str | `""` |  | yes |
| `META_APP_SECRET` | str | *(empty)* | yes | yes |
| `WHATSAPP_ACCOUNT_CHECK_INTERVAL_SECONDS` | int | `21600` |  | yes |
| `WHATSAPP_INBOUND_QUEUE` | str | `"whatsapp_inbound_events"` |  | **no** |
| `WHATSAPP_INBOUND_RETRY_DELAYS_SECONDS` | JSON list | `[5,30,120,600,1800,3600]` |  | yes |
| `WHATSAPP_ACCOUNT_CACHE_RECONCILE_INTERVAL_SECONDS` | float | `60.0` |  | yes |
| `WHATSAPP_SEND_LIMIT_PER_CONVERSATION_PER_MINUTE` | int (0 = off) | `20` |  | yes |
| `WHATSAPP_SEND_LIMIT_PER_USER_PER_MINUTE` | int (0 = off) | `60` |  | yes |
| `WHATSAPP_SEND_LIMIT_PER_NUMBER_PER_DAY` | int (0 = off) | `5000` |  | yes |
| `WHATSAPP_OUTBOUND_POLL_INTERVAL_SECONDS` | float | `2.0` |  | yes |
| `WHATSAPP_OUTBOUND_BATCH_SIZE` | int | `50` |  | yes |
| `WHATSAPP_OUTBOUND_MAX_ATTEMPTS` | int | `3` |  | yes |
| `WHATSAPP_OUTBOUND_SENDING_STALE_TIMEOUT_SECONDS` | int | `900` |  | yes |
| `WHATSAPP_OUTBOUND_OUTCOME_PERSIST_MAX_ATTEMPTS` | int | `3` |  | yes |
