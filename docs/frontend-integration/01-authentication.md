# Authentication

All authentication endpoints live on **auth-service** (`http://localhost:8015/api/v1/auth/*` in dev).
Every other service verifies the same JWT — it never calls auth-service at request time.

> **Updated 2026-12-15: sign-in is by SMS code, there are no passwords.**
> **Migrated:** Sendlo backend, website and mobile application. **Not migrated and explicitly excluded:** Admin panel
> frontend and separate PHP landing-page CMS.
> **Supported numbers: Indian mobile numbers (+91) only.** The backend answers `422` to any other number.
> Implementation record, limits, rollout and open tests: backend repository, `docs/auth/OTP_ONLY_AUTH_MIGRATION.md`.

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

## 2. Registration: mobile number, then email

> **Older clients only. New ones use [§3](#3-sign-in-or-sign-up-mobile-number--code).** One flow signs people in and creates accounts. This one stays for
> released app versions.

There are no passwords. No `auth.users` row exists until the last step; everything before it lives in Redis under an
opaque `registration_id` (30 minutes, `REGISTRATION_SESSION_TTL_SECONDS`).

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    FE->>Auth: POST /register/start {name, phone}
    Auth-->>FE: 201 {registration_id, next_step: "verify_otp"} + SMS code
    FE->>Auth: POST /register/verify-otp {registration_id, channel: "phone", code}
    Auth-->>FE: 200 {next_step: "add_missing_identifier"}
    FE->>Auth: POST /register/add-identifier {registration_id, email}
    Auth-->>FE: 200 + email code
    FE->>Auth: POST /register/verify-otp {registration_id, channel: "email", code}
    Auth-->>FE: 200 {next_step: "complete"}
    FE->>Auth: POST /register/complete {registration_id, device_id?, device_name?}
    Auth-->>FE: 200 {access_token, refresh_token, expires_in}
```

Drive the screens from `next_step`, never from which fields are filled in. Keep `registration_id` in memory or
sessionStorage. A stale one answers 404 `"Registration session expired or not found"`: restart from `/register/start`.

### 2.1 Edge cases the frontend must handle

| Scenario | Response | Do |
|---|---|---|
| The phone or email already has an account | 409 `ACCOUNT_EXISTS` **from `/register/verify-otp`**, once the code proved it is the caller's. `/register/start` and `/add-identifier` never say so | Phone: offer sign-in. Email: offer recovery, or another address on the same registration |
| Email typed wrong | Call `/register/add-identifier` again with another one; it replaces an unverified email | After it is verified: 409 `"This registration already has a verified email"` |
| Wrong code | 401 `OTP_INVALID` | Inline error, keep the field |
| Expired or used code | 401 `OTP_EXPIRED` | Offer a new code |
| Five checks used | 429 `OTP_ATTEMPTS_EXCEEDED` | Only a new code helps |
| Resend within 60 s | 429 `OTP_COOLDOWN` | Run a 60 s countdown |
| 24-hour cap: 10 codes per number or email and purpose, 20 over all purposes, 100 per IP | 429 `OTP_DAILY_LIMIT` | "Too many codes requested. Try again later." The 24 hours start at the first code, not at midnight |
| Per-minute limit of the endpoint | 429 `RATE_LIMITED` | Try again in a minute |
| `/register/complete` too early | 422 | Unreachable when following `next_step` |

Branch on `errors[0].code`, not on the message.

## 3. Sign in or sign up: mobile number + code

> Added 2026-12-21 (`feature/unified-auth`, not deployed yet). Design: backend repository, `docs/auth/UNIFIED_AUTH.md`.

```
POST /auth/phone/start   {phone}                                 → 200, always the same answer
POST /auth/phone/verify  {phone, code, device_id?, device_name?} → tokens
```

One screen for everyone: never ask whether someone has an account. The backend decides once the code is accepted:

| The number | Answer | Do |
|---|---|---|
| Has an account | Tokens | `GET /me`, open the app |
| Has none | Tokens for a new account | `GET /me` says `onboarding_required: true`: see §3.1 |
| Is on a suspended or deleted account, or one with an open deletion request | 401 `UNAUTHORIZED` | "This number can't sign in right now." Don't call the code wrong and don't guess the reason |
| Is on an account that never verified it | 409 `ACCOUNT_EXISTS` | Lead to [recovery](#5-account-recovery) |

- A code is sent to every valid number, so "we sent a code" is always true and says nothing about an account.
- Both calls are sent without a token. A 401 from `verify` is the answer: never refresh and repeat it.

### 3.1 Finishing a new account

A new account has a verified number, no email (`email: null`) and the name `"Sendlo user"`. While `GET /me` returns
`onboarding_required: true`, show one screen and nothing else:

1. `PATCH /auth/me {name}`. Leave the field empty when the name is still `"Sendlo user"`.
2. `POST /auth/email/change/start {new_email}`. 403 `REAUTHENTICATION_REQUIRED` (signed in more than 10 minutes ago): get a
   code with `POST /auth/step-up/request` and send it as `otp_code`.
3. `POST /auth/email/change/verify {code}`, then `GET /me` again.

409 `IDENTIFIER_IN_USE` in step 3 means the person already has an account with that email. Sign out and open recovery with
the email filled in: it moves their number to that account and closes the empty one. Offer "Sign out" on this screen.

### 3.2 The older sign-in calls

```
POST /auth/login/otp/request {phone}                              → 200, always the same answer
POST /auth/login/otp/verify  {phone, code, device_id?, device_name?} → tokens
```

For released app versions. They share codes and limits with `/auth/phone/*` but never create an account:

- The request answers the same whether or not the number has an account. Say "If this number has an account, we sent a
  code", never "code sent to your account".
- An unknown number, a suspended or deleted account, one with an open deletion request, or a number that was never
  verified, gets no code. The way in for the last is [recovery](#5-account-recovery).

For both pairs:

- `phone` in any common format; a bare national number is read as Indian. Store and show E.164.
- `device_id` / `device_name` are optional and only fill the "your devices" screen. Send a stable per-install id.
- Codes are 6 digits, valid for 5 minutes, usable once. `verify` has the same error codes as §2.1.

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
       the user to complete email verification on their existing account (sign in, or recover it by email)
       first, not silently link.
     - Otherwise, the Google identity is **linked** to the existing account (an
       `AuthSecurityEvent(action="GOOGLE_LINKED")` fires and a best-effort security email is sent) and
       login proceeds.
   - **Not found at all** → a brand-new account is created with `email_verified` set from **Google's own
     `email_verified` claim** (not hardcoded true — a Workspace account can report false), no
     phone. (Unchanged by the 2026-10 fix. Note the residual signal: with an unverified Google
     email, "no matching account" succeeds while "matching account" returns 401.)
   - Two concurrent first sign-ins for the same Google account (double tap, retried request) resolve to
     the same new account — the losing request no longer fails with a 500.
3. A session/token pair is issued exactly like mobile-number login, with `login_method: "GOOGLE"`.

### 4.2 Frontend implications of a Google-only account

A user who registered purely via Google may have:
- `phone: null`, `phone_verified: false` on `GET /auth/me`
- no way to sign in by SMS until a number is added and verified

This means such an account **will fail the capability gate**'s `phone_verified` check (see
[§9](#9-the-capability-gate)) until the user goes through `phone/change/start` +
`phone/change/verify` to add and verify a phone number — **your onboarding UI must have a path for
this**, distinct from the OTP-registration flow, since there is no "add phone during Google signup"
step; it's the same authenticated change-phone endpoint pair used post-registration.

### 4.3 Unlinking Google

`POST /auth/google/unlink` (authenticated). Two preconditions enforced server-side, both surfaced as
`422 Validation failed`:
- The account needs a verified mobile number (`"Verify a mobile number before unlinking your Google account"`);
  otherwise no way to sign in would be left.
- The account must have at least one verified recovery identifier — practically always true, since
  email is required, but defensively checked.

Frontend: don't show an "unlink Google" action at all until you know (from `GET /auth/me`,
`google_linked: true`) it's linked, and lead the user to add a number first when `phone_verified` is false.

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
4. On `200`, store tokens exactly as for mobile-number/Google login (same `TokenResponse`, same refresh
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
     created: `email_verified: true`, no phone, name from `full_name` or the email's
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
- signed in within `APPLE_LINK_REAUTH_MAX_AGE_SECONDS` (default 600) → nothing more is needed;
- otherwise `403 REAUTHENTICATION_REQUIRED` → `POST /auth/step-up/request`, then retry with `otp_code` (§10).

The Apple ID's email plays no part (it may differ, or be a relay address). An Apple ID linked to
another account → `409 APPLE_ALREADY_LINKED`; one Apple ID per account. Failures on this route are
`403`, never `401`, so a client's refresh-and-retry never replays the one-time Apple credential.

### 4A.5 Unlinking

`POST /auth/apple/unlink` (authenticated). Requires another sign-in method to remain (a verified
mobile number or a linked Google account) and a verified email or phone — otherwise `422`. Sendlo revokes the token with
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

## 5. Account recovery

For anyone who lost their number, or whose account never had a verified one:

```
POST /auth/recovery/request       {email}                      → 200, always the same answer
POST /auth/recovery/verify        {email, code}                → {recovery_token, expires_in}
POST /auth/recovery/phone/request {recovery_token, phone}      → code to the new number
POST /auth/recovery/phone/verify  {recovery_token, code, device_id?, device_name?} → tokens
```

- The number becomes the account's sign-in number, every other session is revoked, and the account's email is told.
- The token lasts 15 minutes. `401 RECOVERY_SESSION_INVALID` → start again from the email. Keep it in memory only.
- `409 IDENTIFIER_IN_USE`: the number belongs to another account. The user can enter a different one.
- It needs the account's *verified* email. Without one, Google or Apple is the only other way in.
- Don't run refresh-and-retry on these calls; there is no Sendlo session yet.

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
- A revoked session (via `logout`, `sessions/revoke-all`, account recovery, or a phone change) makes
  every future `/refresh` call for it fail with `401 "Session has been revoked"`.
- An access token that has simply expired (normal 15-minute lifetime) is not itself an error condition
  to surface to the user — that's what triggers a silent refresh (see
  [§14 Silent Refresh](04-frontend-architecture.md#silent-refresh)).

### 6.1 Repeating a refresh whose answer was lost (`operation_id`)

```
POST /auth/refresh {refresh_token, operation_id}
```

`operation_id` is optional: a random UUIDv4 the client makes for **one** refresh. When the answer doesn't arrive (no
connection, a timeout, a `5xx`, the app was closed), send the **same token with the same `operation_id`** again:

- the refresh had not happened: it happens now;
- it had: you get the **same new refresh token** again, with a fresh access token. Its expiry doesn't move.

This works for the latest refresh only, until its new token is used, the old token expires or the session ends. The same
token with another `operation_id`, or without one, is still taken for theft and ends the session, as in §6.

Rules for the client:
- Make the id with a secure random generator, never from the token. Treat it like the token: secure storage, never logs.
- Save it **before** sending, tied to that refresh token, so that it survives the app being closed. Remove it only after
  the new tokens are saved.
- A new id for every new refresh. An id that isn't a UUIDv4 is refused with `422`, and the token is not used up.
- `400`/`401`/`403` stay final.

The server only repeats an answer while `REFRESH_REPLAY_ENABLED` is on (off by default). Until then the id is accepted
and a repeat ends the session, as without one.

### 6.2 Concurrency warning

Because refresh tokens are single-use and rotate, **do not fire multiple concurrent `/refresh` calls
for the same session** (e.g. from two browser tabs, or an app + a background service worker) — the
server handles them one after the other, so the loser presents an already-superseded token and gets its
session revoked at once, logging out the winner too. (Only requests with the same `operation_id` get the same answer.) Use a mutex/single-flight pattern for refresh (see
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

`sessions/revoke-all` logs the caller out too — after calling it, the frontend must clear its own tokens and redirect to login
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
| 3 | Has a way to sign in (verified phone, Google or Apple) | `PASSWORD_NOT_SET` (old name, kept for released clients) | "Please add a verified mobile number or link a Google account." | Route to adding a phone number. Never show the word "password" |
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

## 10. Confirming a sensitive action (step-up)

Changing the email or phone and linking an Apple ID need a recent sign-in. When the session is older than 10 minutes
the call answers `403 REAUTHENTICATION_REQUIRED`:

1. `POST /auth/step-up/request` (authenticated) → `{channel, destination}`: a code goes to the account's verified phone,
   or to its email if it has none. `destination` is already masked; show it.
   An account with neither gets `403 REAUTHENTICATION_REQUIRED` from this call too: sign out and in again.
2. Repeat the original call with `otp_code`. A wrong or expired code is `403` (`OTP_INVALID`, `OTP_EXPIRED`), not 401, so
   clients don't refresh. After five checks it is `429 OTP_ATTEMPTS_EXCEEDED`.

Deleting the account always needs its own code, however recent the sign-in: [ch15](15-account-deletion.md).

## 11. Email/phone change (authenticated)

Two structurally identical pairs:

```
POST /auth/email/change/start  {new_email, otp_code?}
POST /auth/email/change/verify {code}
POST /auth/phone/change/start  {new_phone, otp_code?}
POST /auth/phone/change/verify {code}
```

- `start` may need `otp_code` (§10). It stores the new identifier **pending** for 10 minutes and sends a code to the
  **new** identifier. It does not say whether that is taken.
- `verify` answers `409 IDENTIFIER_IN_USE` if it belongs to another account. Replacing a verified
  number signs out all other devices; adding a first number doesn't.
- A wrong code is `401 OTP_INVALID`: don't refresh-and-retry it, that would spend a second attempt.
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

- `/register/verify-otp` — the verified identifier already belongs to another account.
- `/google/callback` — Google's email matches an existing, verified account → **auto-links** (not a
  conflict) only when Google reports that email as verified (otherwise `401`, see §4.1); if the
  existing account's email isn't verified yet it **is** a `409`.
- `/apple/callback` — **never auto-links.** A new Apple ID whose email matches any existing account is
  `409 ACCOUNT_LINK_REQUIRED`; linking is the explicit, re-authenticated `/apple/link` (§4A.4).
- `/email/change/verify`, `/phone/change/verify`, `/recovery/phone/verify` — target identifier already belongs to another account.

There is no path anywhere for a user to combine two separate Sendlo accounts into one (e.g. "I signed
up with email first, then later with Google using the same email, now I have two accounts and want to
merge them and their automations"). If your product needs this, it needs a new backend endpoint —
**do not build a frontend flow implying account merging is possible today.**

## 13. State diagram — account lifecycle

```mermaid
stateDiagram-v2
    [*] --> Onboarding: phone/verify (new number)
    Onboarding --> Active: email/change/verify
    [*] --> Registering: register/start (older clients)
    Registering --> Registering: verify-otp (add_missing_identifier)
    Registering --> Active: register/complete (creates auth.users row + logs in)
    [*] --> Active: google/callback (new Google user)

    Active --> Active: login / refresh / logout (any device)
    Active --> Active: recovery / phone change (revokes other sessions)
    Active --> IncompleteProfile: Google login with no phone yet
    IncompleteProfile --> Active: phone/change/start + verify

    Active --> InstagramDisconnected: never connected, or disconnect, or token expired
    InstagramDisconnected --> InstagramConnected: oauth/connect + oauth/callback
    InstagramConnected --> InstagramDisconnected: accounts/{id}/disconnect, or token expiry
```

`Onboarding` is `onboarding_required: true` on `GET /me`. `IncompleteProfile` and `InstagramDisconnected` are not real backend states/columns — they are
**derived** client-side (and via the capability gate) from `email_verified` / `phone_verified` /
`has_credential` / instagram-status, not stored as an explicit enum anywhere. Model them the same way
in your frontend store rather than inventing a `status` field the API doesn't return.
