# Password → mobile OTP migration

**This is the authoritative document for Sendlo's OTP sign-in.** The website and mobile repositories link here and
describe only what is specific to their client. If a document disagrees with this one, check the code, then fix both.

**Migrated:** Sendlo backend, website and mobile application.
**Not migrated and explicitly excluded:** Admin panel frontend and separate PHP landing-page CMS. Both still show a
password login. The admin *API* did change, so the current admin panel can't sign in to this backend (§5). The panel's
source was not available for this work; statements about it come from its documented contract.

Status (2026-12-15): implemented and tested locally on branch `feature/otp-only-auth` in all three repositories. Not
committed, pushed or deployed. Based on backend `1e8b777`, web `d3877eb`, mobile `723ec7a` (the work started on `cee254d`;
the commits between are unrelated and local).

Contents: [1 Inventory](#1-password-inventory-before-the-change) · [2 New flows and API](#2-new-flows-and-api-contract) ·
[3 OTP security](#3-otp-security) · [4 Database](#4-database-plan) · [5 Rollout](#5-rollout) ·
[6 What still mentions passwords](#6-what-still-mentions-passwords) ·
[7 Limitations and outstanding tests](#7-known-limitations-and-outstanding-tests)

| Also see | For |
|---|---|
| [Authentication](../frontend-integration/01-authentication.md), [API reference](../frontend-integration/02-api-reference.md) | Client contract: every field, response and error |
| [Account deletion](../frontend-integration/15-account-deletion.md) | Deletion code and public status flow |
| [Admin authentication](../admin-frontend-integration/01-overview-and-auth.md) | Admin API contract |
| [OTP limits review](OTP_LIMITS_REVIEW.md) | Whether the limits are right, and what to change |
| Website repo `docs/OTP_AUTHENTICATION.md`, mobile repo `docs/OTP_AUTHENTICATION_MOBILE.md` | Screens and client behaviour |

## 1. Password inventory (before the change)

### 1.1 User API (auth-service, prefix `/api/v1/auth`)

| Endpoint | How a password was used | Code | Tables |
|---|---|---|---|
| `POST /login` | email or phone + password | `api/v1/auth.py`, `AuthService.login` | `auth.users.password_hash`, `auth.login_attempts`, `auth.sessions` |
| `POST /register/start`, `/resend-otp`, `/verify-otp`, `/add-identifier` | steps leading to set-password; already OTP | `AuthService.register_*`, `registration_session.py` | Redis only |
| `POST /register/set-password` | required to create the account | `AuthService.register_set_password` | `auth.users` |
| `POST /password/forgot`, `/password/reset` | OTP, then a new password | `AuthService.forgot_password` / `reset_password` | `auth.users`, `auth.sessions` |
| `POST /password/change` | current + new password | `AuthService.change_password` | `auth.users`, `auth.sessions` |
| `POST /apple/link` | `current_password` as step-up confirmation | `AuthService._require_recent_authentication` | `auth.user_identities` |
| `POST /google/unlink`, `/apple/unlink` | refused unless a password was set | `AuthService.unlink_*` | `auth.users`, `auth.user_identities` |
| `POST /me/deletion-request` | password **or** emailed code | `account_deletion_service.py`, `api/v1/account_deletion.py` | `auth.account_deletion_requests` |

Supporting code: `schemas/auth.py`, `schemas/account_deletion.py`, `services/credentials.py` (a password counted as the
account's credential), `repositories/user_repository.py::set_password`, `workers/rebuild_capability_cache.py`.

### 1.2 Admin API (admin-service, prefix `/api/v1/admin`)

| Endpoint | How a password was used | Code |
|---|---|---|
| `POST /auth/bootstrap` | password for the first super admin | `services/admin_auth_service.py` |
| `POST /auth/login` | email + password | `services/admin_auth_service.py` |
| `POST /auth/password/forgot`, `/auth/password/reset` | emailed OTP, then a new password | `services/password_reset_service.py` |
| `POST /admins` | super admin typed the new admin's password | `services/admin_management_service.py` |
| `POST /admins/{id}/force-password-reset` | forced a reset | `services/admin_management_service.py` |

Table: `admin.admin_users.password_hash` (NOT NULL), `password_reset_required`. The table had **no phone column**.

### 1.3 Shared library

`security/password.py` (Argon2 hash/verify), `validators/password.py` (strength rules), `capabilities.py`
(`PASSWORD_NOT_SET`), `event_bus/events.py` (`PASSWORD_CHANGED`). Only auth-service and admin-service used the helpers.

### 1.4 Database columns

| Column | Nullable | Introduced by |
|---|---|---|
| `auth.users.password_hash` | yes (since `a109936f51d6`) | `919b1777f43f` |
| `admin.admin_users.password_hash` | no | admin init migration |
| `admin.admin_users.password_reset_required` | no | admin phase 1.1 migration |
| `auth.sessions.login_method` | no | values `EMAIL_PASSWORD`, `PHONE_PASSWORD`, `GOOGLE`, `APPLE` |

### 1.5 Web app (`sendlo-frontend/src`)

| Screen / component | Password use |
|---|---|
| `app/(auth)/login` | email or phone + password |
| `app/(auth)/register`, `/verify`, `/add-identifier`, `/set-password` | last step sets a password |
| `app/(auth)/forgot-password`, `app/(auth)/reset-password` | recovery |
| `components/settings/settings-security-panel`, `change-password-dialog` | change password |
| `components/settings/settings-delete-account-panel` | password confirmation |
| `components/shared/password-input`, `password-match-hint`, `password-strength` | inputs |
| `components/shared/capability-error-panel`, `components/auth/register-progress`, `brand-panel-content` | wording / routing |

Data layer: `api/auth.ts`, `types/auth.ts`, `types/accountDeletion.ts`, `lib/validation.ts`, `lib/accountDeletion.ts`,
`store/registrationStore.ts`, `hooks/auth/use{Login,ForgotPassword,ResetPassword,ChangePassword,RegisterSetPassword,AccountDeletion}`,
`services/{error,errorMessages,interceptor}.ts`.

### 1.6 Mobile app (`sendlo-mobile/src`)

| Screen / component | Password use |
|---|---|
| `app/(auth)/login` → `login-password` | identifier, then password |
| `app/(auth)/register` → `register-name` → `register-verify-otp` → `register-add-identifier` → `register-set-password` | last step sets a password |
| `app/(auth)/forgot-password`, `reset-password` | recovery |
| `app/profile` | change password; unlink-Google wording |
| `app/delete-account` (in the current redesign: `app/delete-account-confirm`) | password confirmation |
| `components/ui/password-requirements`, `form-input` | inputs |

Data layer: `services/{auth,account-deletion}.ts`, `store/{session.tsx,login-draft.ts,registration-draft.ts}`,
`hooks/{use-change-password,use-account-deletion}.ts`, `lib/{registration,auth-errors,login-identifier,account-deletion}.ts`,
`lib/api/client.ts`, `mocks/*.mock.ts`, `i18n/locales/en.ts`.

### 1.7 OTP pieces that already existed and are reused

`OtpService` (generation, HMAC storage, limits), `SmsSender` (MSG91 as transport only), `EmailSender`,
`RegistrationSessionStore`, and admin-service → auth-service `/internal/otp/*`.

### 1.8 Not user authentication (left alone)

SMTP, Postgres, Redis, RabbitMQ and MinIO passwords; compose files, backup scripts and CI variables; the Android
keystore; provider tokens and API keys (MSG91, Google, Apple, Meta, Razorpay).

## 2. New flows and API contract

User API prefix `/api/v1/auth`, admin API prefix `/api/v1/admin`. "Tokens" is the unchanged `TokenResponse`; JWT
claims, lifetimes, refresh rotation and session rows did not change, so every other service accepts the new sessions.

**Supported numbers: Indian mobile numbers (+91) only.** The backend enforces this (`normalize_phone` in shared-lib) for
registration, sign-in, recovery, number change, admin sign-in and enrolment, and a number set by an admin. Ten digits
starting 6 to 9 are accepted, in any common format; other countries and Indian landlines get a `422` with
`errors: [{"field": "phone", "message": "Only Indian mobile numbers (+91) are supported"}]`. The website and the mobile app
check the same rule before sending. Accounts that already have another number: §5.1.

### 2.1 Users

> Since 2026-12-21 the clients use one flow for signing in and signing up, `/phone/start` and `/phone/verify`:
> [UNIFIED_AUTH.md](UNIFIED_AUTH.md). "Register" and "Sign in" below stay for released app versions.

| Flow | Calls |
|---|---|
| Register | `POST /register/start {name, phone}` → code by SMS → `/register/verify-otp {registration_id, channel: "phone", code}` → `/register/add-identifier {registration_id, email}` → code by email → `/register/verify-otp {…, channel: "email", code}` → `/register/complete {registration_id, device_id?, device_name?}` → tokens (200) |
| Sign in | `POST /login/otp/request {phone}` → `/login/otp/verify {phone, code, device_id?, device_name?}` → tokens |
| Recover (lost, missing or unverified number) | `POST /recovery/request {email}` → `/recovery/verify {email, code}` → `{recovery_token, expires_in}` → `/recovery/phone/request {recovery_token, phone}` → `/recovery/phone/verify {recovery_token, code, …device}` → tokens. All other sessions are signed out |
| Confirm a sensitive action | `POST /step-up/request` (JWT) → `{channel, destination}` (masked) → pass the code as `otp_code` to the action |
| Change email / phone | `POST /email/change/start {new_email, otp_code?}` + `/verify {code}`; `POST /phone/change/start {new_phone, otp_code?}` + `/verify {code}` |
| Link Apple | `POST /apple/link {…, otp_code?}` |
| Delete account | `POST /me/deletion-request/otp` → `{channel, destination}` → `POST /me/deletion-request {otp_code, reason?}` |

- Request endpoints answer the same for known and unknown numbers and emails.
- `next_step` is `verify_otp`, `add_missing_identifier` or `complete` (was `set_password`).
- An email or phone that already has an account is reported (409 `ACCOUNT_EXISTS` / `IDENTIFIER_IN_USE`) only after the
  caller has entered the code sent to it.
- `otp_code` is needed only when the sign-in is older than 10 minutes; without it the call answers
  403 `REAUTHENTICATION_REQUIRED`. Account deletion always needs a code.
- The step-up and deletion codes go to the verified phone, or to the verified email if the account has no verified phone.
- Replacing a verified number signs out every other device. Adding a first number does not.
- A suspended or deleted account, one with an open deletion request, or a number that was never verified gets the normal
  200 answer but no code.

### 2.2 Admins

| Flow | Calls |
|---|---|
| Bootstrap | `POST /auth/bootstrap {secret, name}` |
| Enrol a number (first sign-in, or after a reset) | `POST /auth/enroll/request {email}` → `/auth/enroll/verify {email, code}` → `{enrollment_token}` → `/auth/enroll/phone/request {enrollment_token, phone}` → `/auth/enroll/phone/verify {enrollment_token, code}` → tokens |
| Sign in | `POST /auth/otp/request {phone}` → `/auth/otp/verify {phone, code}` → tokens |
| Create an admin | `POST /admins {email, name}` |
| Reset an admin's sign-in | `POST /admins/{id}/reset-sign-in`: clears the number, ends their sessions; they enrol again |

Enrolment is refused once an admin has a verified number. `AdminUserResponse` has `phone_enrolled` instead of
`password_reset_required`.

### 2.3 Error codes (`errors[0].code`), user API

| Code | Status | Meaning |
|---|---|---|
| `OTP_INVALID` | 401 (403 for a step-up code) | Wrong code |
| `OTP_EXPIRED` | 401 (403 for a step-up code) | Expired, already used, or never sent |
| `OTP_ATTEMPTS_EXCEEDED` | 429 | Five checks used; ask for a new code |
| `OTP_COOLDOWN` | 429 | A code was sent less than 60 s ago |
| `OTP_DAILY_LIMIT` | 429 | 24-hour cap for this number, email or network |
| `RATE_LIMITED` | 429 | Per-minute limit of the endpoint (§3) |
| `REAUTHENTICATION_REQUIRED` | 403 | Call `/step-up/request`, retry with `otp_code`. If `/step-up/request` itself answers this, the account has no verified phone or email: sign in again |
| `RECOVERY_SESSION_INVALID`, `ENROLLMENT_SESSION_INVALID` | 401 | The 15-minute session ended; start again |
| `ACCOUNT_EXISTS`, `IDENTIFIER_IN_USE` | 409 | The verified email or number belongs to another account |
| `PASSWORD_AUTH_REMOVED` | 410 | A removed password endpoint was called |

**The admin API differs.** A failed code check is always 401, also for `OTP_ATTEMPTS_EXCEEDED`. Cooldown and 24-hour limits
on a code request are 429 `RATE_LIMITED` ("Please wait before requesting another code"), not `OTP_COOLDOWN` or
`OTP_DAILY_LIMIT`.

### 2.4 Removed endpoints (410 `PASSWORD_AUTH_REMOVED`)

`/auth/login`, `/auth/register/set-password`, `/auth/password/{forgot,reset,change}`, `/admin/auth/login`,
`/admin/auth/password/{forgot,reset}`, `/admin/admins/{id}/force-password-reset`. The handlers read no body and touch no
account, and there is no password hashing or comparison code left in any service.

## 3. OTP security

| Requirement | How |
|---|---|
| Short expiry | 5 minutes (`OTP_EXPIRE_SECONDS`). A wrong guess no longer extends it |
| Resend cooldown | 60 s, claimed atomically (`SET NX`): of N parallel requests one sends |
| Attempt limit, also under parallel requests | 5 per code. The attempt is counted inside Redis **before** the code is compared, so N parallel guesses cost N attempts (SEC-05) |
| No replay | A correct code is consumed with an atomic compare-and-delete: two parallel correct requests cannot both succeed |
| Per-number and per-network limits | In 24 hours: 10 codes per number (or email) and purpose, 20 over all purposes, 100 per IP. The window starts at the first code, not at midnight. Plus the per-minute limits below |
| Real client IP | Nginx and uvicorn no longer trust a client-sent `X-Forwarded-For` (SEC-01); IPv6 clients are limited per /64 |
| No enumeration | Same answer, and the same limits, for unknown accounts |
| Storage and comparison | HMAC-SHA256 with `OTP_HMAC_SECRET`, bound to purpose and identifier; constant-time comparison |
| Purpose binding | Each purpose has its own namespace: a sign-in code cannot delete an account |
| Recovery and enrolment tokens | Random, stored as SHA-256, 15 minutes, single use |

Requests per IP and minute (429 `RATE_LIMITED`):

| Limit | Endpoints |
|---|---|
| 5 | `/register/start`, `/register/complete` |
| 10 | Everything that sends a code: `/register/resend-otp`, `/register/add-identifier`, `/login/otp/request`, `/phone/start`, `/recovery/request`, `/recovery/phone/request`, `/step-up/request`, `/{email,phone}/change/start` |
| 30 | Everything that checks a code: `/register/verify-otp`, `/login/otp/verify`, `/phone/verify`, `/recovery/verify`, `/recovery/phone/verify`, `/{email,phone}/change/verify` |
| 10 | `/google/callback`, `/apple/callback`, `/apple/link` (one shared counter) |
| 10 / 30 | Account deletion: code requests and the public code check / all other deletion calls |
| 5 / 10 / 5 / 20 | Admin: code requests / code checks / bootstrap / refresh |

These are the implemented values. Whether they are the right ones: [OTP limits review](OTP_LIMITS_REVIEW.md).

### 3.1 Codes and numbers in logs

MSG91 takes the code and the number only as URL parameters ([its reference](https://docs.msg91.com/otp/sendotp)), and
`httpx` logs every request URL at INFO. Until this change, auth-service therefore wrote every SMS code and full number to
its log. Now:

- auth-service and admin-service call `configure_logging(..., protect_credentials=True)`. HTTP client loggers stay at
  WARNING even with `LOG_LEVEL=DEBUG`, and every finished log line, tracebacks and uvicorn's own output included, is
  redacted (`sendlo_shared/logging/privacy.py`).
- `SmsSender` never puts the URL or an `httpx` exception into the error it raises, and removes the code and number from
  MSG91's error text, which is also returned to the API caller.
- Each send logs one line: `sms_sender.accepted`, `.provider_rejected` (HTTP 200 with `"type": "error"`),
  `.unexpected_response` (HTTP 200 without a readable `"type": "success"`), `.http_error` or `.transport_error`, with the
  masked number, HTTP status, latency, MSG91's request id and our `request_id`.
- Only `"type": "success"` counts as sent. Anything else is a 502 `EXTERNAL_SERVICE_ERROR`, and the user can ask again at
  once. Sign-in and recovery requests can't say so, because that would reveal that the account exists: they answer "is being
  sent" before MSG91 does, and after a failure keep the 60 s cooldown, like a number without an account. Alert on
  `otp.delivery_failed` to notice those.
- Nginx doesn't log query strings ([runbook §6.4](../operations/runbook.md#64-nginx)).

Moving to MSG91's Flow API (`/api/v5/flow`), which takes everything in the body, would remove the cause. It needs a
separately approved SMS template.

**Logs written before this change** still contain numbers and expired codes. A code is useless after 5 minutes, but the
numbers are personal data. For the owner to approve: limit who can read the auth-service container logs and any copies of
them; after deploying, check that new lines are clean; then recreate the container, which drops its old log, and delete
copies and backups past an agreed date. The compose file sets no log size limit for auth-service, so also give it the
`max-size`/`max-file` limits the GMB services have.

## 4. Database plan

**This change.** One additive migration: admin-service `d7a1c5e9b3f2` (after `c9e2f4a7d815`) adds
`admin.admin_users.phone` (nullable, unique index) and `phone_verified_at` (nullable). Auth-service needs none. Upgrade →
downgrade → upgrade was run on a disposable database only.

**Kept on purpose, unused:** `auth.users.password_hash`, `admin.admin_users.password_hash` (NOT NULL, new rows store `!`,
which is no valid hash) and `password_reset_required`. Existing hashes are untouched, which keeps a rollback possible.

**Later, as a separately reviewed migration, not written here:** once the release has been stable long enough that a
rollback is ruled out: (1) make `admin.admin_users.password_hash` nullable; (2) deploy a release whose models no longer
contain the three columns; (3) back up; (4) drop them. Destructive and irreversible: needs its own approval.

## 5. Rollout

Nothing below has been done. Order matters, and **step 5 blocks the release**.

1. **Count who cannot sign in by SMS** (read-only, production):

   ```sql
   SELECT count(*) AS accounts,
          count(*) FILTER (WHERE phone_verified_at IS NULL) AS need_another_way_in,
          count(*) FILTER (WHERE phone_verified_at IS NULL AND email_verified_at IS NULL AND google_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM auth.user_identities i WHERE i.user_id = u.id)) AS locked_out
   FROM auth.users u WHERE deleted_at IS NULL AND is_active;
   ```

   `need_another_way_in`: they can use Google, Apple, or recovery with their verified email. Consider telling them first.
   `locked_out`: no verified phone, no verified email and no linked provider, so they cannot recover by themselves. Expected to be 0,
   because sign-up always verified an email; if it isn't, plan a support process before the release.
   Run the query in §5.1 (numbers outside India) as well.
2. **Check configuration**: `DEBUG=false` (otherwise a crash returns its traceback to the caller); `OTP_HMAC_SECRET` is a real secret (the service does not refuse to start with the
   placeholder); production `.env` does not pin the old limits (`OTP_MAX_PER_DAY_PER_IDENTIFIER=5`, `…_PER_IP=20` are too low now that every sign-in uses a code); the MSG91 DLT template
   text suits sign-in as well as sign-up; SMS balance and alerts cover the higher volume.
3. **Check the proxy path**: which address reaches the container Nginx, whether a CDN sits in front, and that port 8010
   is not reachable from outside. If it is, `X-Forwarded-For` can be forged again.
4. **Apply the admin migration**, then deploy auth-service **before** admin-service (admin-service calls new channels).
   All 12 API images must be rebuilt for the uvicorn proxy setting.
5. **Solve the admin panel first: this blocks the release.** Its frontend is excluded from this change and was built for
   `POST /admin/auth/login`, which now answers 410. Deploying this backend locks every admin out of the panel until a
   separate, approved change gives it the calls in §2.2. Then deploy web and backend together: old web pages cannot sign
   in afterwards.
6. **Mobile**: released versions before this change can no longer sign in or register (they get 410); signed-in users
   stay signed in. Publish the new version and wait for adoption, or accept the forced update.
7. **Each admin enrols** a number through `/auth/enroll/*` at first sign-in. Do the Super Admins first.

**Rollback:** redeploy the previous images. Password hashes are intact, so old accounts work; accounts and admins created
meanwhile have no password and need the old reset flow. Leave the two new columns in place.

**Codes in flight** at deploy time stop working (new key format); people ask for another one.

### 5.1 Accounts with a number outside India

Nothing is changed or deleted for them. They stay signed in, can still sign in with Google or Apple, can switch to an
Indian number while signed in (the confirmation code still goes to their current number), can recover by email with an
Indian number, and can still delete their account. They can no longer sign in with the old number. Anyone with neither a
verified email nor Google or Apple would be locked out, so run this before the release and contact whoever it finds.
Read-only, counts only:

```sql
BEGIN TRANSACTION READ ONLY;
SELECT CASE WHEN u.phone ~ '^\+91' THEN 'Indian, not a mobile' ELSE 'other country' END AS number_kind,
       count(*) AS accounts,
       count(*) FILTER (WHERE u.phone_verified_at IS NOT NULL) AS signs_in_with_number,
       count(*) FILTER (WHERE u.email_verified_at IS NULL AND u.google_id IS NULL AND i.user_id IS NULL) AS would_be_locked_out
FROM auth.users u
LEFT JOIN (SELECT DISTINCT user_id FROM auth.user_identities) i ON i.user_id = u.id
WHERE u.phone IS NOT NULL AND u.deleted_at IS NULL AND u.phone !~ '^\+91[6-9][0-9]{9}$'
GROUP BY 1;
ROLLBACK;
```

### Accepted risks

- Whoever controls the email can recover the account, as with the old password reset. The account's
  email is told, and every other session ends.
- Anyone can use up a number's codes for 24 hours. Fallbacks: recovery by email, Google, Apple. See the
  [OTP limits review](OTP_LIMITS_REVIEW.md#4-using-up-someone-elses-allowance).
- `/register/start` sends an SMS to an unverified number: bounded by the limits above, but SMS cost needs monitoring.
- A recycled phone number gives its new owner the account until the previous owner recovers it.
- Access tokens already issued stay valid until they expire (15 minutes), as before.

## 6. What still mentions passwords

| Where | Why |
|---|---|
| The three database columns in §4 | Kept until a reviewed migration |
| Capability code `PASSWORD_NOT_SET` | Released clients match on it; it now means "no way to sign in" |
| `login_method` values `EMAIL_PASSWORD`, `PHONE_PASSWORD` in old session rows | History |
| `PASSWORD_CHANGED` in the event schema | Old events must still parse |
| `retired_password_auth` routers | The 410 answers |
| Admin panel frontend | Explicitly excluded. Still has its password login, which this backend answers with 410 (§5) |
| Landing-page CMS (`sendlo-landing`, separate PHP/MySQL app) | Explicitly excluded. Its own admin login still uses email + password; it does not use the Sendlo API |
| Older reports and plans in `docs/` | Historical; not rewritten. [docs/README.md](../README.md) lists those that describe password sign-in |

## 7. Known limitations and outstanding tests

**Limitations**

- Accounts with a number outside India can't sign in with it any more (§5.1).
- When a sign-in or recovery code can't be sent, the user isn't told (§3.1); they can ask again after 60 s. "Accepted"
  means that MSG91 took the message, not that the operator delivered it.
- A number's codes can be used up by someone else, and an unauthenticated caller can spend the five checks of a code that
  is on its way to its owner ([review](OTP_LIMITS_REVIEW.md)).
- There is no count of failed checks across codes, and no notice to the owner about them.
- There is no second way to receive a sign-in code (no WhatsApp, voice or authenticator app).
- If an admin changes a user's number, it becomes unverified. The user needs recovery, Google or Apple to get back in.
- Linking and unlinking Apple exists in the API, but neither the website nor the mobile app has a screen for it.
- App-store reviewers cannot receive a code. Since Task 12 (2026-12-17, not deployed) one dedicated account can sign in
  with a fixed code while `STORE_REVIEW_DEMO_ENABLED` is on (off by default): see
  [STORE_REVIEW_DEMO_ACCOUNT.md](STORE_REVIEW_DEMO_ACCOUNT.md).

**Tested locally (2026-12-15):** automated tests of the shared library, auth-service and admin-service; web unit tests,
type check, lint and build; mobile unit tests and type check. Failures that already existed before this change:
admin-service 72 (same number at the baseline commit), website 1 (`retry-policy.test.ts`).

**Not tested:** a real SMS through MSG91; the flows in a real browser or on a device or emulator; rebuilt Docker images;
analytics-service's test suite; the migration on a copy of production data; production behaviour of the per-IP limits behind the
real proxy; load.
