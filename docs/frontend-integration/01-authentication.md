# Authentication

All authentication endpoints live on **auth-service** (`http://localhost:8015/api/v1/auth/*` in dev).
Every other service verifies the same JWT — it never calls auth-service at request time.

## 1. The token model

- **Access token**: JWT, `HS256`, default lifetime **15 minutes** (`ACCESS_TOKEN_EXPIRE_MINUTES`).
  Claims: `sub` (user id, UUID string), `type: "access"`, `iat`, `exp`, `jti`, `sid` (session id, ties
  back to a row in `auth.sessions`), `iss` (`"sendlo"`), `aud` (`"sendlo-api"`).
- **Refresh token**: JWT, same algorithm, default lifetime **30 days**
  (`REFRESH_TOKEN_EXPIRE_DAYS`). Same claim shape but `type: "refresh"`. The raw token is never stored
  server-side — only its SHA-256 hash (`auth.sessions.refresh_token_hash`), and it is **rotated on
  every use** (a new refresh token is issued and the old hash is replaced) with **reuse detection**
  (see [§6](#6-refresh-token-rotation--reuse-detection)).
- Every protected endpoint (across **all four services**) expects `Authorization: Bearer <access_token>`.
  There is no cookie-based session anywhere in this backend — it is bearer-token only.
- `expires_in` in every token response is in **seconds** (`access_token_expire_minutes * 60`), matching
  OAuth2 convention — plan your silent-refresh timer off this value, not a hardcoded 15 minutes.

### Frontend rule of thumb

Store the access token in memory (or a short-lived, non-httpOnly store) and the refresh token wherever
your platform's best practice is (secure cookie for web, Keychain/Keystore for mobile). Never decode
the JWT client-side to make authorization decisions beyond reading `sub`/`exp` for UI purposes — the
backend is the source of truth, and in particular the **capability gate** (§9) is enforced from Redis,
not from anything in the token.

## 2. Registration — OTP-first, dual-identifier

Unlike a typical "sign up with email+password in one call" flow, Sendlo's registration is a
**multi-step, OTP-verified, dual-identifier** flow. No `auth.users` row is created until the very last
step; everything before that lives in Redis under a signed `registration_id`
(`RegistrationSessionStore`, TTL `REGISTRATION_SESSION_TTL_SECONDS`, default 1800s = 30 minutes).

**Why dual-identifier:** the account must end up with *both* a verified email and a verified phone
number before a password can be set — you start with one, verify it, then are forced to add and verify
the other.

### 2.1 Step-by-step

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    participant Redis
    participant SMTP/MSG91

    FE->>Auth: POST /register/start {name, email XOR phone}
    Auth->>Redis: create registration session (signed registration_id)
    Auth->>SMTP/MSG91: send OTP to the one identifier given
    Auth-->>FE: 201 {registration_id, next_step: "verify_otp"}

    FE->>Auth: POST /register/verify-otp {registration_id, channel, code}
    Auth->>Redis: mark that channel verified
    alt only one identifier so far
        Auth-->>FE: 200 {next_step: "add_missing_identifier"}
    else both present and verified
        Auth-->>FE: 200 {next_step: "set_password"}
    end

    opt next_step was add_missing_identifier
        FE->>Auth: POST /register/add-identifier {registration_id, the OTHER of email/phone}
        Auth->>SMTP/MSG91: send OTP to the new identifier
        Auth-->>FE: 200 (no next_step returned here)
        FE->>Auth: POST /register/verify-otp {registration_id, channel, code}
        Auth-->>FE: 200 {next_step: "set_password"}
    end

    FE->>Auth: POST /register/set-password {registration_id, password, device_id?, device_name?}
    Auth->>Auth: create auth.users row (only now does the account exist)
    Auth->>Auth: create auth.sessions row, issue tokens
    Auth-->>FE: 201 {access_token, refresh_token, expires_in}
```

### 2.2 Endpoints in this flow

See full request/response schemas in [API Reference § Registration](02-api-reference.md#registration).
Quick summary of the state machine `next_step` can be:

- `"verify_otp"` — returned by `/register/start`. Always the very next step.
- `"add_missing_identifier"` — returned by `/register/verify-otp` when only one of email/phone has been
  verified so far.
- `"set_password"` — returned by `/register/verify-otp` once **both** email and phone are verified.
  This is the signal to show the "create a password" screen.

`/register/resend-otp` and `/register/add-identifier` do not return a `next_step` — the frontend
should already know what screen it's on from its own local flow state, keyed by `registration_id`.

### 2.3 Frontend state machine recommendation

Model registration as an explicit finite state machine keyed by `registration_id`, not by guessing from
which fields are filled in:

```
START ──(register/start 201)──▶ AWAITING_OTP
AWAITING_OTP ──(verify-otp, next_step=add_missing_identifier)──▶ AWAITING_SECOND_IDENTIFIER
AWAITING_OTP ──(verify-otp, next_step=set_password)──▶ AWAITING_PASSWORD
AWAITING_SECOND_IDENTIFIER ──(add-identifier 200)──▶ AWAITING_OTP  (loop back, for the 2nd identifier)
AWAITING_PASSWORD ──(set-password 201)──▶ AUTHENTICATED
```

Persist `registration_id` in memory/sessionStorage (not localStorage — it's meant to be short-lived and
single-use) so a page refresh mid-registration doesn't lose the user's place. If the Redis session
expires (30 min default) any call against a stale `registration_id` returns
**404 `"Registration session expired or not found"`** — on that response, restart from `/register/start`.

### 2.4 Registration edge cases the frontend must handle

| Scenario | Backend behavior | Frontend behavior |
|---|---|---|
| Both `email` and `phone` omitted, or both provided, to `/register/start` | `422` — Pydantic model validator `_exactly_one_identifier` | Client-side validate before submit; only one field should ever be enterable at a time in the UI |
| Email/phone already belongs to an existing account | `409 Conflict` — `"An account with this {channel} already exists"` | Show "already have an account? Log in" — do not silently retry |
| Wrong/expired OTP code | `401` — `"Incorrect code"` (or `"Code expired or not found"`) | Show inline error, keep the code input focused. Attempts are capped — see below |
| Too many wrong OTP attempts (`OTP_MAX_ATTEMPTS`, default 5) | `429` — `"Too many incorrect attempts; request a new code"` (the OTP is deleted from Redis) | Force a "resend code" action; do not keep showing a code-entry field for the same code |
| Resend requested before cooldown (`OTP_RESEND_COOLDOWN_SECONDS`, default 60s) elapses | `429` — `"Please wait before requesting another code"` | Disable the resend button and run a client-side 60s countdown to match |
| Daily OTP quota hit (per-identifier: `OTP_MAX_PER_DAY_PER_IDENTIFIER`=5, per-IP: `OTP_MAX_PER_DAY_PER_IP`=20) | `429` | Show a "try again tomorrow" / "contact support" message — this is not resolvable by waiting a short time |
| `/register/add-identifier` called with a channel that's already set on this registration | `409 Conflict` — `"This registration already has a {channel}"` | Should be unreachable if the frontend follows the state machine; treat as a bug signal, not a user-facing retry |
| `/register/set-password` called before both identifiers are verified | `422 Validation failed` | Should be unreachable if following `next_step`; do not show a password screen until `next_step === "set_password"` |
| Password too weak | `422` with `errors: [{field: "password", message: ...}]` (see [§10 Password policy](#10-password-policy)) | Show field-level errors from `errors[]`, not just `message` |

## 3. Login (email or phone + password)

`POST /auth/login` accepts a single `identifier` field — the backend infers channel by checking for
`"@"` in the string (`"@"` present → email channel, else phone channel) and normalizes accordingly
(lowercase+trim for email, E.164 via `phonenumbers` assuming region `IN` for a bare national number,
for phone). The frontend does **not** need to pick a channel — send whatever the user typed into one
field.

```json
POST /api/v1/auth/login
{
  "identifier": "creator@example.com",
  "password": "hunter22",
  "device_id": "web-chrome-9f2a",
  "device_name": "Chrome on macOS"
}
```

- `device_id`/`device_name` are optional, free-form, and never validated against a device registry —
  they only populate the `auth.sessions` row for the "your devices" screen. Send a stable per-install
  identifier here if you have one (e.g. a persisted UUID in `localStorage`/mobile keychain) so returning
  logins on the same device show up as "the same session" line in the UI, rather than generating one
  new-looking row per login.
- The backend also parses the `User-Agent` header server-side (via `user_agents`) to populate
  `browser`/`os` on the session — you do not need to send these.
- **Never reveals which part was wrong.** Unknown identifier, inactive account, and wrong password all
  return the identical `401 "Invalid credentials"` — this is deliberate (anti account-enumeration). Do
  not build UI that tries to guess "email not found" vs "wrong password" from the response; there is no
  signal to distinguish them.
- **Brute-force lock**: after **10** failed attempts for the same normalized identifier within a
  **15-minute** rolling window, login is rejected with `429 "Too many failed login attempts. Try again
  later."` — regardless of whether the 11th attempt would have had the correct password. There's also a
  coarser **per-IP** rate limit (`10 requests/60s`, `Depends(login_rate_limit)`) in front of the whole
  endpoint, independent of the per-identifier brute-force counter.

## 4. Google Sign-In

Sendlo uses the **authorization-code flow**, not the client-side "One Tap" ID-token flow: the client
obtains a one-time authorization `code` from Google and posts it to Sendlo, which redeems it
server-side with the **Web application** client's secret (the client never holds a secret and never
sends Google tokens to Sendlo). There is one endpoint for every platform:

| Client | How it gets the `code` | Status (audited 2026-10-14) |
|---|---|---|
| Web | Google authorization redirect (`@react-oauth/google` / `expo-auth-session` on web) with an HTTPS `redirect_uri` registered on the Web client | **Implemented** — the production web path (server side covered by automated tests; end-to-end sign-in in production was not re-run for this audit) |
| iOS / Android (native SDK) | `@react-native-google-signin/google-signin` with `webClientId` = the Web client and `offlineAccess: true`, which returns a `serverAuthCode` | **Backend ready, unverified end to end.** Post the code with `redirect_uri: ""`; auth-service forwards that empty value to Google unchanged (fixed 2026-10-14 — it used to be replaced by `GOOGLE_REDIRECT_URI`). Not yet tested against the real Google OAuth configuration on a device |
| iOS / Android (`expo-auth-session` + custom scheme) | Browser redirect to `sendlo://…` | **Not supported** — the Web client rejects custom-scheme redirects; don't build this |

Request (web):

```json
POST /api/v1/auth/google/callback
{
  "code": "4/0AY0e-g7...",
  "redirect_uri": "https://app.sendlo.app/auth/google/callback",
  "device_id": "web-chrome-9f2a",
  "device_name": "Chrome on macOS"
}
```

`redirect_uri` is sent to Google exactly as given and must match whatever the client used when it
obtained the code (Google validates it during the exchange):

| `redirect_uri` in the request | Sent to Google |
|---|---|
| omitted or `null` | `GOOGLE_REDIRECT_URI` from auth-service config |
| `""` (empty string) | `""` — required for native Google Sign-In SDK `serverAuthCode`s |
| any other string | that string, unchanged (web) |

**PKCE**: the endpoint also accepts an optional `code_verifier`, forwarded to Google only when present.
Send it only if the authorization request carried a `code_challenge` (e.g. `expo-auth-session`, which
enables PKCE by default). Codes from the native Google Sign-In SDK are not PKCE codes — omit the field.
Web flows without PKCE keep omitting it. See [frontend handbook §15.2](../frontend-handbook/15-mobile-integration.md#152-google-sign-in-expo--web-works-native-pending-device-test).

**Configuration (auth-service):** `GOOGLE_CLIENT_ID` (the Web application client; it is also the only
accepted id_token audience — there is no allow-list), `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`
(fallback when `redirect_uri` is omitted). Native apps additionally need an **iOS** OAuth client and an
**Android** OAuth client (package `com.sendlo.mobile` + signing-certificate SHA-1, one per
signing key: debug, EAS, Play App Signing) **in the same Google Cloud project**; those are client-side
only and are never configured on the backend.

**Sessions:** every provider ends in the same canonical Sendlo session — `TokenResponse` from
`_issue_new_session`, refresh rotation with reuse detection (§6), logout per session (§7). Google
tokens are never stored or returned; the Google login only proves identity once.

### 4.1 What happens server-side

1. Sendlo exchanges `code` for Google's `id_token`, and **verifies** its signature (against Google's
   live JWKS), `aud` (must equal `GOOGLE_CLIENT_ID`), and `iss` (`accounts.google.com` or
   `https://accounts.google.com` — both accepted).
2. Looks up an existing user by Google's `sub` claim.
   - **Found** → logs them in directly.
   - **Not found**, but an account already exists with that Google-reported email:
     - If **Google's own `email_verified` claim is not `true`** (false, missing, or anything other
       than an unambiguous true) → `401 "Invalid credentials"` — the same generic message as every
       other credential failure, and checked before anything about the existing account, so the
       response reveals nothing about that account's state. **Security fix (2026-10):** previously
       this case auto-linked, which let a Google identity with an unverified email attach itself to
       someone else's Sendlo account. Only linking *by email* is affected — an already-linked Google
       account (found by `sub`) keeps signing in exactly as before.
     - If that existing account's email is **not yet verified** → `409 Conflict`
       `"An account with this email already exists but is not yet verified"`. The frontend should route
       the user to complete email verification on their existing (password-based, presumably) account
       first, not silently link.
     - Otherwise, the Google identity is **linked** to the existing account (an
       `AuthSecurityEvent(action="GOOGLE_LINKED")` fires and a best-effort security email is sent) and
       login proceeds.
   - **Not found at all** → a brand-new account is created with `email_verified` set from **Google's own
     `email_verified` claim** (not hardcoded true — a Workspace account can report false), no phone, no
     password. (Unchanged by the 2026-10 fix. Note the residual signal: with an unverified Google
     email, "no matching account" succeeds while "matching account" returns 401.)
   - Two concurrent first sign-ins for the same Google account (double tap, retried request) resolve to
     the same new account — the losing request no longer fails with a 500.
3. A session/token pair is issued exactly like password login, with `login_method: "GOOGLE"`.

### 4.2 Frontend implications of a Google-only account

A user who registered purely via Google may have:
- `phone: null`, `phone_verified: false` on `GET /auth/me`
- No password set (`password_hash is null` server-side — not exposed in the API, but relevant to your
  UI logic below)

This means such an account **will fail the capability gate**'s `phone_verified` check (see
[§9](#9-the-capability-gate)) until the user goes through `phone/change/start` +
`phone/change/verify` to add and verify a phone number — **your onboarding UI must have a path for
this**, distinct from the OTP-registration flow, since there is no "add phone during Google signup"
step; it's the same authenticated change-phone endpoint pair used post-registration.

### 4.3 Unlinking Google

`POST /auth/google/unlink` (authenticated). Two preconditions enforced server-side, both surfaced as
`422 Validation failed`:
- The account must already have a password set (`"Set a password before unlinking your Google
  account"`) — otherwise unlinking would leave the account with **no** way to log in at all.
- The account must have at least one verified recovery identifier — practically always true, since
  email is required, but defensively checked.

Frontend: don't show an "unlink Google" action at all until you know (from `GET /auth/me`,
`google_linked: true`) it's linked, and disable/hide it if the user has no password yet — or better,
force a "set a password first" interstitial when they try.

## 4A. Sign in with Apple (native iOS)

**Behind a feature flag, off by default.** While `APPLE_SIGN_IN_ENABLED=false`, every
`/auth/apple/*` route returns `404` exactly like a route that doesn't exist. Backend implemented and
tested (on `main` since `ab8c4da`). As of 2026-10-14 the route is **deployed in production** (an
unauthenticated `GET /api/v1/auth/apple/callback` answers `405`, not `404`), but whether the flag is on there
is unverified. Apple Developer configuration is unverified; the mobile implementation exists in the mobile
repo's working tree, switched off; **no end-to-end test against Apple yet.** Full endpoint contracts:
[API reference](02-api-reference.md#sign-in-with-apple). Expo implementation steps and the
per-provider readiness matrix: [frontend handbook §15.2A–15.2B](../frontend-handbook/15-mobile-integration.md#152a-sign-in-with-apple-ios--backend-ready-flag-off).

### 4A.1 Client flow (iOS, AuthenticationServices / `expo-apple-authentication`)

1. Generate a fresh random **raw nonce** (≥ 16 chars; e.g. 32 random bytes, base64url) per attempt.
2. Start Apple's sign-in with scopes `FULL_NAME` + `EMAIL`, passing as the request `nonce` the
   **lowercase hex SHA-256 of the raw nonce** (not the raw nonce itself).
3. Post `identity_token`, `authorization_code`, the **raw** nonce and (if Apple returned it) the name to
   `POST /auth/apple/callback`. Apple returns the name — and sometimes the email — only on the user's
   **first** authorization, so send whatever you got; omit `full_name` otherwise.
4. On `200`, store tokens exactly as for password/Google login (same `TokenResponse`, same refresh
   rotation, `login_method: "APPLE"` in sessions/login history).

Each identity token is **single-use**: a second submission of the same token fails (`401`), even if
the first request failed for another reason (409/422/502). Retry by restarting the Apple flow with a
new nonce — never by resending the same body. Add `/auth/apple/callback` to the client's
"don't refresh-and-retry on 401" list, like `/auth/login`.

### 4A.2 What happens server-side

1. The identity token is verified: RS256 signature against Apple's published keys (by `kid`), issuer
   exactly `https://appleid.apple.com`, audience in the configured allow-list (`APPLE_CLIENT_IDS` —
   the iOS bundle ID, `com.sendlo.mobile`), not expired, issued no more than `APPLE_ID_TOKEN_MAX_AGE_SECONDS` (default 600)
   ago, and `nonce` == SHA-256(raw nonce). Then the token is claimed once (Redis) to block replay.
2. The account is resolved by Apple's stable subject (`sub`) — **never by email**:
   - **Linked Apple ID** → that account signs in (suspended/deleted → `401 "Invalid credentials"`).
     Name/email sent on a returning sign-in never change the profile.
   - **New Apple ID, no verified email in the token** → `422` `APPLE_EMAIL_REQUIRED` (`users.email` is
     required). The user can remove Sendlo under Settings › Apple ID › Sign in with Apple and try
     again, sharing an email.
   - **New Apple ID whose email matches an existing account** → `409` `ACCOUNT_LINK_REQUIRED`.
     **Never auto-merged.** Route the user to sign in with their existing method, then link Apple
     from security settings (§4A.4). (This reveals that the email has an account — to someone Apple
     has just verified owns that email.)
   - **New Apple ID, verified email, no conflict** → the authorization code is exchanged with Apple
     (Sendlo keeps Apple's refresh token, encrypted, solely to revoke it later), then a new account is
     created: `email_verified: true`, no phone, no password, name from `full_name` or the email's
     local part. A private-relay address (`…@privaterelay.appleid.com`) is a normal email here.
3. A standard Sendlo session is issued (`login_method: "APPLE"`).

### 4A.3 Apple-only accounts and the capability gate

Same as a Google-only account (§4.2): `phone_verified: false` until the user adds a phone via
`phone/change/start` + `verify`. A linked Apple ID **does** count as a credential (`has_credential` /
no `PASSWORD_NOT_SET`), but is not evidence of a verified phone. Security-notice emails to a
private-relay address only arrive once Sendlo's sending domain is registered with Apple (operational
prerequisite, see §4A.6).

### 4A.4 Linking an Apple ID to an existing account

`POST /auth/apple/link` (authenticated) with a fresh Apple credential. Requires **re-authentication**:
- account has a password → send `current_password`;
- password-less (Google-only) account → the current session must come from a login within
  `APPLE_LINK_REAUTH_MAX_AGE_SECONDS` (default 600); otherwise `403 REAUTHENTICATION_REQUIRED` —
  sign in again, then retry.

The Apple ID's email plays no part (it may differ, or be a relay address). An Apple ID linked to
another account → `409 APPLE_ALREADY_LINKED`; one Apple ID per account. Failures on this route are
`403`, never `401`, so a client's refresh-and-retry never replays the one-time Apple credential.

### 4A.5 Unlinking

`POST /auth/apple/unlink` (authenticated). Requires another sign-in method to remain (a password or a
linked Google account) and a verified email or phone — otherwise `422`. Sendlo revokes the token with
Apple **first**; if Apple is unreachable the unlink fails with `502` and nothing changes (safe to
retry). On success the Apple ID no longer signs in to this account.

### 4A.6 Not yet in place (blockers before enabling in production)

- Apple Developer configuration (Sign in with Apple capability on the App ID, a dedicated Sign in with
  Apple key) and production secret injection — none of which is in this repository.
- Registering Sendlo's email sending domain/address for Apple's private relay.
- The mobile implementation.
- **Creator self-service account deletion** (App Store Guideline 5.1.1(v)) is implemented behind
  `ACCOUNT_DELETION_ENABLED`, which is **OFF**. See [ch15](15-account-deletion.md). Apple token
  revocation runs in the auth purge step (`DELETE /internal/users/{id}/purge`), which the deletion worker
  runs last. The flag, a public URL and the legal wording are open release items.
- `AuthSecurityEvent` (`auth.security_event`) is **not** published for Apple link/unlink: its
  `action` is a closed set that notification-service and analytics-service validate strictly, so
  adding `APPLE_LINKED`/`APPLE_UNLINKED` needs those consumers redeployed in the same release. The
  security-notice email is still sent.

## 5. Password reset (forgotten password) vs. password change (logged in)

These are two entirely separate endpoint pairs — do not conflate them in your routing.

### 5.1 Forgot/reset (unauthenticated)

```
POST /auth/password/forgot   {identifier}              → always 200, never reveals if the account exists
POST /auth/password/reset    {identifier, code, new_password} → verifies OTP, sets new password
```

- `forgot` **always** returns `200 "If an account exists, a verification code was sent"` — including
  for an identifier that doesn't exist at all (silent no-op server-side, no enumeration). **Never**
  show a different message based on whether you think the account exists.
- `reset` re-uses the exact same OTP machinery as registration (same Redis key shape, same
  cooldown/attempt/daily limits described in [§2.4](#24-registration-edge-cases-the-frontend-must-handle)).
- On success: **every session for that user is revoked** (`AuthSecurityEvent(action="SESSIONS_REVOKED")`
  fires, a best-effort security email is sent). The frontend must treat this exactly like a fresh login
  is required afterward — `reset` does **not** return tokens; redirect to the login screen after a
  successful reset.

### 5.2 Change (authenticated)

```
POST /auth/password/change {current_password, new_password}
```

- Requires the **current** password (re-verified server-side even though the caller is already
  authenticated) — `401 "Current password is incorrect"` if wrong.
- On success: **every other session is revoked, but the session making the change survives** — the
  caller stays logged in on the device they're using right now. No new tokens are returned/needed.
- If you show a "log out other devices" confirmation UI, this is the endpoint that already does that
  as a side effect — don't call `sessions/revoke-all` afterward too, or you'll also log out the
  current device.

## 6. Refresh token rotation & reuse detection

```
POST /auth/refresh {refresh_token} → {access_token, refresh_token, expires_in}
```

- **Every** call to `/refresh` invalidates the presented refresh token and issues a brand-new one
  (rotation) — the frontend must **always overwrite its stored refresh token** with the one from the
  response, never keep reusing the original.
- If a refresh token is presented that has **already been rotated away** (i.e., it was valid once but a
  newer one has since superseded it for the same session), the backend interprets this as a possible
  **token theft / replay** and **revokes the entire session** immediately, returning `401 "Refresh
  token reuse detected; session revoked"`. This is not recoverable by retrying — the frontend must treat
  this exactly like an expired session: clear all stored tokens and redirect to login. This is a strong
  signal something went wrong with your token storage (e.g. two tabs/processes both tried to refresh
  concurrently with the same stale token, or a token was leaked) — consider logging/reporting this case
  distinctly from an ordinary expiry.
- A revoked session (via `logout`, `sessions/revoke-all`, `password/reset`, or `password/change`) makes
  every future `/refresh` call for it fail with `401 "Session has been revoked"`.
- An access token that has simply expired (normal 15-minute lifetime) is not itself an error condition
  to surface to the user — that's what triggers a silent refresh (see
  [§14 Silent Refresh](04-frontend-architecture.md#silent-refresh)).

### 6.1 Concurrency warning

Because refresh tokens are single-use and rotate, **do not fire multiple concurrent `/refresh` calls
for the same session** (e.g. from two browser tabs, or an app + a background service worker) — the
loser of the race will present an already-superseded token and get its session revoked, logging out
the winner too. Use a mutex/single-flight pattern for refresh (see
[§14](04-frontend-architecture.md#silent-refresh)).

## 7. Logout

```
POST /auth/logout   (authenticated; revokes only the current session/device)
```

Idempotent — calling it twice, or on an already-revoked session, is not an error. There is no request
body; the session to revoke is read from the access token's own `sid` claim, so the frontend cannot
(and does not need to) pass a session id.

## 8. Sessions ("your devices") & login history

```
GET  /auth/sessions            → active (unrevoked) sessions only, with is_current flag
POST /auth/sessions/revoke-all → revokes every session (including the current one)
GET  /auth/login-history       → up to 50 most recent sessions, active or not, no is_current flag
```

Two distinct endpoints, easy to conflate:
- **`/sessions`** — "manage your logged-in devices" screen. Only ever-active rows. Each entry marks
  `is_current: true` for whichever session made *this* request (compares against the JWT's `sid`), so
  the frontend can render "this device" distinctly and disable a revoke button for it (there is no
  per-session revoke endpoint — only `revoke-all`, which logs out **everything including the caller**).
- **`/login-history`** — "recent login activity" / security screen. Includes revoked/expired sessions
  too, each flagged `active: boolean` (`revoked_at is None`). No `is_current` here at all — don't try
  to compute one from this list.

`sessions/revoke-all` logs the caller out too (unlike `password/change`'s "except current session"
behavior) — after calling it, the frontend must clear its own tokens and redirect to login
immediately; there is no session left to keep using.

## 9. The capability gate

`automation-service`'s entire `/automation/*` router (all 5 CRUD endpoints) is wrapped in a single
capability dependency, enforced **before** any route handler runs. It is **not** part of auth-service
and **not** encoded in the JWT — it's read live from Redis on every gated request (see
`sendlo_shared/capabilities.py`), specifically so that a verification/connection state change takes
effect immediately without waiting for a token to expire.

### 9.1 Checks, in order, and what each 403 means

| Order | Check | `errors[0].code` | Message | Fix in the frontend |
|---|---|---|---|---|
| 1 | Email verified | `EMAIL_NOT_VERIFIED` | "Please verify your email address." | Route to email verification (a Google account almost never hits this — email comes pre-verified) |
| 2 | Phone verified | `PHONE_NOT_VERIFIED` | "Please verify your phone number." | Route to `phone/change/start` → `phone/change/verify` — **this is the one a Google-only signup will hit** |
| 3 | Has a credential (password or Google) | `PASSWORD_NOT_SET` | "Please set a password or link a Google account." | Should be unreachable via the OTP registration path (password is mandatory there); relevant only for defensive coding |
| 4 (if `REQUIRE_INSTAGRAM_CONNECTION=true`) | Instagram connected | `INSTAGRAM_NOT_CONNECTED` | "Please connect your Instagram account first." | Route to the Instagram connect flow ([§ below](#instagram-oauth-connect-flow) in the next doc) |
| 4b | Instagram token not expired | `INSTAGRAM_RECONNECT_REQUIRED` | "Your Instagram connection has expired. Please reconnect." | Route to reconnect (same connect flow — Meta will silently refresh if the user is still authorized) |

Every one of these is a `403` with the standard envelope's `errors` array populated as
`[{"code": "...", "message": "..."}]` — **the frontend should branch on `errors[0].code`**, not on
`message` text, since the code is the stable machine-readable contract.

### 9.2 Frontend recommendation

Build a single "onboarding checklist" gate component that:
1. Reads capability state from `GET /auth/me` (`email_verified`, `phone_verified`) +
   `GET /instagram/status` (`connected`, `token_valid`) — **before** ever hitting an
   `/automation/*` endpoint, so the user sees the right screen proactively instead of via a caught 403.
2. Also catches the 403 codes above as a defensive fallback (state can change between an initial check
   and a later mutating call — e.g. the Instagram token expiring mid-session).
3. Gates the *creation* of automations specifically — there's no reason to block viewing/reading
   marketing pages, settings, etc. on this; the backend only actually enforces it on
   `/automation/*` routes.

## 10. Password policy

Enforced identically everywhere a password is accepted (`sendlo_shared/validators/password.py`) — one
policy, one place:

- Minimum **8** characters
- At least one letter
- At least one digit
- No special-character or uppercase/lowercase-mix requirement (deliberately — the codebase's own
  comment cites NIST 800-63B favoring length over complexity rules)

A violation returns `422` with `errors` containing one entry per failed rule, e.g.:

```json
{
  "success": false,
  "message": "Password does not meet strength requirements",
  "data": null,
  "errors": [
    {"field": "password", "message": "Must be at least 8 characters"},
    {"field": "password", "message": "Must contain at least one digit"}
  ]
}
```

Mirror all three rules client-side for instant feedback, but always defer to the server's `errors[]`
as the actual gate — don't hardcode a stricter or looser client-only rule.

## 11. Email/phone change (authenticated)

Two structurally identical pairs:

```
POST /auth/email/change/start  {new_email}
POST /auth/email/change/verify {code}
POST /auth/phone/change/start  {new_phone}
POST /auth/phone/change/verify {code}
```

- `start` checks the new identifier isn't already taken (`409 Conflict` if so), stores it **pending**
  in Redis (`otp:pending_change:{user_id}:{channel}`, 10-minute TTL — hardcoded, not configurable),
  and sends an OTP to the **new** identifier (not the old one).
- `verify` takes just `{code}` — no need to resend the new identifier, it's already pending
  server-side keyed by the authenticated user.
- If the 10-minute pending-change TTL lapses before `verify` is called: `422 "No pending email/phone
  change found"` — the frontend must restart from `start`.
- On success, a best-effort notice email is sent to the user's **old** email (for the email-change
  case, this is literally "we changed your email, if this wasn't you...", sent before the in-memory
  record of the old address is gone).

## 12. Account merge / duplicate-identifier conflicts

There is **no explicit "merge accounts" endpoint or flow** in this backend. What exists instead is
conflict *prevention*, surfaced as `409 Conflict` at each of these call sites:

- `/register/start`, `/register/add-identifier` — identifier already belongs to another account.
- `/google/callback` — Google's email matches an existing, verified account → **auto-links** (not a
  conflict) only when Google reports that email as verified (otherwise `401`, see §4.1); if the
  existing account's email isn't verified yet it **is** a `409`.
- `/apple/callback` — **never auto-links.** A new Apple ID whose email matches any existing account is
  `409 ACCOUNT_LINK_REQUIRED`; linking is the explicit, re-authenticated `/apple/link` (§4A.4).
- `/email/change/start`, `/phone/change/start` — target identifier already belongs to another account.

There is no path anywhere for a user to combine two separate Sendlo accounts into one (e.g. "I signed
up with email first, then later with Google using the same email, now I have two accounts and want to
merge them and their automations"). If your product needs this, it needs a new backend endpoint —
**do not build a frontend flow implying account merging is possible today.**

## 13. State diagram — account lifecycle

```mermaid
stateDiagram-v2
    [*] --> Registering: register/start
    Registering --> Registering: verify-otp (add_missing_identifier)
    Registering --> Active: set-password (creates auth.users row + logs in)
    [*] --> Active: google/callback (new Google user)

    Active --> Active: login / refresh / logout (any device)
    Active --> Active: password change/reset (may revoke other sessions)
    Active --> IncompleteProfile: Google login with no phone yet
    IncompleteProfile --> Active: phone/change/start + verify

    Active --> InstagramDisconnected: never connected, or disconnect, or token expired
    InstagramDisconnected --> InstagramConnected: oauth/connect + oauth/callback
    InstagramConnected --> InstagramDisconnected: accounts/{id}/disconnect, or token expiry
```

`IncompleteProfile` and `InstagramDisconnected` are not real backend states/columns — they are
**derived** client-side (and via the capability gate) from `email_verified` / `phone_verified` /
`has_credential` / instagram-status, not stored as an explicit enum anywhere. Model them the same way
in your frontend store rather than inventing a `status` field the API doesn't return.
