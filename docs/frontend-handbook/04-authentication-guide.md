# 4. Authentication Guide

All authentication lives on **auth-service** (`{AUTH_API_URL}/auth/*`). Every other service only
*verifies* the same JWT — they never call auth-service at request time. Full endpoint contracts are in
[Chapter 5](05-api-integration-guide.md); this chapter is the conceptual flow guide.

## 4.1 The token model

- **Access token** — JWT, 15 minutes default lifetime. Sent as `Authorization: Bearer <access_token>`
  on every authenticated request, to every service.
- **Refresh token** — JWT, 30 days default lifetime, **single-use and rotating**: every call to
  `/auth/refresh` invalidates the presented token and issues a brand-new one. The old one is dead the
  instant a new one is issued — presenting it again is treated as **token theft** and revokes the whole
  session (see §4.7).
- **No cookies, no server sessions.** Bearer-token only, on every platform.
- `expires_in` is returned in **seconds** on every token-issuing response — always compute your
  refresh-timer countdown from this value, never hardcode 15 minutes.

## 4.2 Registration — OTP-first, dual-identifier

This is the flow most likely to surprise a frontend engineer coming from a typical "email + password
in one call" SaaS: Sendlo requires **both a verified email and a verified phone number** before an
account exists at all. No user record is created until the very last step.

```mermaid
stateDiagram-v2
    [*] --> AwaitingOtp: POST /register/start (name + ONE of email/phone)
    AwaitingOtp --> AwaitingSecondIdentifier: verify-otp -> next_step=add_missing_identifier
    AwaitingOtp --> AwaitingPassword: verify-otp -> next_step=set_password
    AwaitingSecondIdentifier --> AwaitingOtp: add-identifier (sends OTP to the other channel)
    AwaitingPassword --> Authenticated: set-password (account created + auto-logged-in)
```

Step-by-step API calls (bodies/responses fully specified in
[Chapter 5 §Registration](05-api-integration-guide.md#post-authregisterstart)):

1. `POST /register/start {name, email XOR phone}` → `{registration_id, next_step: "verify_otp"}`
2. `POST /register/verify-otp {registration_id, channel, code}` → `{next_step}` — either
   `"add_missing_identifier"` (only one identifier verified so far) or `"set_password"` (both done)
3. *(only if needed)* `POST /register/add-identifier {registration_id, the OTHER identifier}` → sends a
   new OTP, loop back to step 2 for that channel
4. `POST /register/set-password {registration_id, password}` → `{access_token, refresh_token, expires_in}`
   — the account now exists **and** the user is logged in, in the same call.

**Frontend rule**: treat `registration_id` as an opaque token — store it in a dedicated
`registrationStore` (Zustand, not persisted to disk), never parse it, never construct one client-side.
It expires after 30 minutes of inactivity; any call against an expired one returns `404`, meaning
"restart from step 1."

## 4.3 Login

```mermaid
sequenceDiagram
    participant App
    participant Auth as auth-service
    App->>Auth: POST /login {identifier, password, device_id, device_name}
    Note over App,Auth: identifier is ONE field — email or phone, the backend infers which
    alt credentials valid, account active
        Auth-->>App: 200 {access_token, refresh_token, expires_in}
        App->>App: store tokens, GET /me, navigate to Dashboard
    else invalid identifier/password/inactive account
        Auth-->>App: 401 "Invalid credentials" (always identical message — no enumeration)
    else 10+ failed attempts for this identifier in 15 minutes
        Auth-->>App: 429 Too many failed login attempts
    end
```

Send whatever the user typed (email or phone) into a **single** `identifier` field — do not build a
channel toggle. Never build UI that tries to distinguish "wrong password" from "no such account" — the
backend deliberately returns the identical message for both.

## 4.4 Google Sign-In

Uses the **authorization-code flow**: the client obtains a one-time `code` from Google and hands it to
Sendlo, which redeems it server-side with the **Web application** client's secret (the app never holds
a secret). Current status (2026-10-14; details and setup in
[Chapter 15 §15.2](15-mobile-integration.md#152-google-sign-in-expo--web-works-native-pending-device-test)):

- **Web:** implemented — Google redirect with an HTTPS `redirect_uri` on the Web client, optionally with
  PKCE (`code_verifier` is accepted and forwarded only when present).
- **Native iOS/Android:** the native Google Sign-In SDK's `serverAuthCode` (configured with the Web
  client as `webClientId`) to the same endpoint with `redirect_uri: ""` — the backend forwards the empty
  value to Google since 2026-10-14; **not yet verified on a device**, so keep it switched off.
- **`expo-auth-session` with a `sendlo://` redirect on native:** not supported — don't build it.

```mermaid
sequenceDiagram
    participant App
    participant Google
    participant Auth as auth-service
    App->>Google: obtain authorization code (web: redirect flow; native: SDK serverAuthCode + redirect_uri "" — unverified, see above)
    App->>Auth: POST /google/callback {code, redirect_uri, code_verifier?}
    Auth->>Google: exchange code (+ code_verifier if present) -> verified id_token (server-side)
    alt existing Google-linked user
        Auth-->>App: 200 tokens (login)
    else email matches an existing account AND Google says the email is not verified
        Auth-->>App: 401 "Invalid credentials" (never auto-linked; 2026-10 security fix)
    else email matches an existing VERIFIED account (Google email verified)
        Auth-->>App: 200 tokens (auto-links Google to that account)
    else email matches an existing UNVERIFIED account
        Auth-->>App: 409 Conflict — route user to verify their existing account first
    else brand-new
        Auth-->>App: 200 tokens (new account created, no phone/password yet)
    end
```

**Critical UX consequence**: a brand-new Google account has **no phone number** and **no password**.
`GET /me` will show `phone: null, phone_verified: false`. Your onboarding UI must have a standalone
"add and verify your phone" screen reachable **after** Google sign-in completes — this is the same
`phone/change/start` + `phone/change/verify` pair used post-registration, not a special Google-only
endpoint. See [Chapter 6](06-screen-flows.md) for exactly where this screen sits in the flow.

### 4.4A Sign in with Apple (iOS)

Backend implemented on `main` but **disabled** (`APPLE_SIGN_IN_ENABLED=false` → every `/auth/apple/*`
route is `404`). The route is deployed in production (flag state unverified); Apple Developer configuration
is unverified; the mobile implementation exists but is switched off (§15.2A). Unlike
Google, a new Apple ID whose email matches an existing account is **never auto-linked** (`409
ACCOUNT_LINK_REQUIRED`); linking is the explicit, re-authenticated `POST /auth/apple/link`. Same
"no phone yet" onboarding consequence as Google. Contract:
[Authentication §4A](../frontend-integration/01-authentication.md#4a-sign-in-with-apple-native-ios); Expo
steps: [Chapter 15 §15.2A](15-mobile-integration.md#152a-sign-in-with-apple-ios--backend-ready-flag-off).

## 4.5 Password reset vs. password change — two different flows

| | Forgot/Reset (logged out) | Change (logged in) |
|---|---|---|
| Endpoints | `POST /password/forgot` → `POST /password/reset` | `POST /password/change` |
| Requires current password? | No (OTP instead) | Yes, re-verified server-side |
| Returns tokens? | **No** — redirect to login after | No — current session stays valid |
| Effect on other sessions | **All** sessions revoked | **Other** sessions revoked, current one survives |
| Enumeration-safe? | Yes — `forgot` always returns 200 regardless of whether the account exists | N/A (already authenticated) |

## 4.6 Email / phone change (authenticated)

Two structurally identical start/verify pairs. `start` checks the new value isn't already taken
(`409` if so), stores it **pending** server-side for **10 minutes**, and sends an OTP to the **new**
identifier. `verify` takes just the code. If 10 minutes elapse before verifying, the pending change is
gone — restart from `start`.

## 4.7 Token refresh, rotation, and reuse detection

```mermaid
sequenceDiagram
    participant App
    participant Auth as auth-service
    App->>Auth: POST /refresh {refresh_token: T1}
    Auth-->>App: 200 {access_token: A2, refresh_token: T2}
    Note over App: MUST discard T1, store T2

    App->>Auth: POST /refresh {refresh_token: T1}  (bug: T1 reused, e.g. a race)
    Auth->>Auth: T1 no longer matches the session's current hash
    Auth->>Auth: revoke the ENTIRE session immediately
    Auth-->>App: 401 "Refresh token reuse detected; session revoked"
    Note over App: This is NOT recoverable. Hard logout, no retry.
```

**Never fire two concurrent `/refresh` calls for the same session** — e.g. from two browser tabs, or a
foreground call racing a background-fetch call on mobile. The loser presents an already-rotated token
and the reuse-detection logic revokes the session, logging out the winner too. Your `services/refresh.ts`
must implement a single-flight mutex (see [Chapter 8](08-api-layer.md)) — this is not optional
polish, it is required for the app to not randomly log users out.

## 4.8 Session expiry & silent refresh

```mermaid
flowchart LR
    A["Access token issued, expires_in=900s"] --> B{"Time to expiry < threshold?\n(e.g. 60s buffer)"}
    B -- no --> C["Use existing access token"]
    B -- yes --> D["Acquire refresh mutex"]
    D --> E["POST /refresh"]
    E -- success --> F["Store new tokens, proceed"]
    E -- 401 any reason --> G["Hard logout: clear tokens + query cache, redirect to login"]
```

Implement this **proactively** (check before every authenticated call, refresh ahead of expiry) rather
than purely reactively (wait for a 401, then refresh-and-retry). Still keep exactly **one** reactive
fallback (a 401 on a business call triggers one refresh-and-retry, never a loop) to absorb clock skew
or a missed proactive check.

## 4.9 Auto-logout triggers

Force a full logout (clear `authStore`, clear the entire React Query cache, redirect to the login
screen) on:
- Any `401` from `/refresh` itself, for any reason (expired, revoked, or reuse-detected).
- A successful `POST /sessions/revoke-all` (this call revokes the **caller's own** session too — unlike
  `password/change`, which does not).
- A successful `POST /logout`.
- App boot with no refresh token in secure storage, on a route requiring authentication.

Do **not** auto-logout on a `401` from an ordinary business endpoint before attempting exactly one
silent refresh — an expired access token is the expected common case, not a security event.

**Server-side revocation is not instant for access tokens.** Logout, revoke-all, password reset/change and
admin suspension revoke *refresh* tokens/sessions only; an access token that was already issued keeps
working on every service until its own `exp` (default 15 minutes), because services verify the JWT
without a session lookup. Clear tokens locally first; see
[Chapter 15 §15.10](15-mobile-integration.md#1510-session-lifetime-and-what-logged-out-means-server-side)
for the full table. *(Added 2026-10-12, verified against `shared-lib/sendlo_shared/security/dependencies.py`.)*

## 4.10 Device sessions ("your devices")

`GET /sessions` returns only currently-**active** sessions, each flagged `is_current: boolean` so the
UI can label "this device" and disable revoking it individually (there is **no per-session revoke
endpoint** — only `POST /sessions/revoke-all`, which revokes everything **including the caller**).
`GET /login-history` is a **separate, differently-shaped** endpoint: up to 50 most recent
sessions (active or not), each flagged `active: boolean`, with **no `id` and no `is_current`** — do not
reuse one TypeScript interface for both.

Always send `device_id`/`device_name` on login/register/Google-callback calls — a stable per-install
identifier (persisted UUID) lets returning logins on the same device show up as one recognizable row
instead of a fresh-looking one every time.

## 4.11 Capability Gates

Every route under `automation-service`'s `/automation/*` prefix requires — in addition to a valid
access token — passing a **capability check**, enforced live from a Redis-backed cache, not from
anything in the JWT (so a verification/connection change takes effect immediately, not after the token
expires).

```mermaid
flowchart TD
    A["Request to /automation/*"] --> B{"email_verified?"}
    B -- no --> R1["403 EMAIL_NOT_VERIFIED"]
    B -- yes --> C{"phone_verified?"}
    C -- no --> R2["403 PHONE_NOT_VERIFIED"]
    C -- yes --> D{"has password, linked Google or linked Apple?"}
    D -- no --> R3["403 PASSWORD_NOT_SET"]
    D -- yes --> E{"Instagram connected?\n(if REQUIRE_INSTAGRAM_CONNECTION)"}
    E -- no --> R4["403 INSTAGRAM_NOT_CONNECTED"]
    E -- yes --> F{"Instagram token still valid?"}
    F -- no --> R5["403 INSTAGRAM_RECONNECT_REQUIRED"]
    F -- yes --> G["Request proceeds"]
```

| `errors[0].code` | Meaning | Frontend action |
|---|---|---|
| `EMAIL_NOT_VERIFIED` | Account's email isn't verified | Route to email verification |
| `PHONE_NOT_VERIFIED` | Account's phone isn't verified — **the case every Google-only signup hits** | Route to `phone/change/start` → `verify` |
| `PASSWORD_NOT_SET` | No password, no linked Google and no linked Apple ID | Route to "set a password" |
| `INSTAGRAM_NOT_CONNECTED` | No connected Instagram account | Route to the Instagram connect flow |
| `INSTAGRAM_RECONNECT_REQUIRED` | Was connected, token has since expired | Route to reconnect (same connect flow) |

**Build a proactive gate, not just a reactive one.** Compute an onboarding step from `GET /me` +
`GET /instagram/status` **before** the user ever attempts to create an automation, and route them
through the right screen. Still catch these five codes defensively on any mutating automation call,
since state can change mid-session (e.g. the Instagram token expiring while the user has the create
form open).

## 4.12 Account merge — does not exist

There is **no "merge two accounts" flow**. What exists is conflict *prevention*: a `409 Conflict` any
time a registration/change flow would create a duplicate email/phone, and *automatic linking* when a
Google sign-in's email matches an existing **verified** account **and Google reports that email as
verified**. Apple never auto-links (`409 ACCOUNT_LINK_REQUIRED`, then explicit `POST /auth/apple/link`). If a user ends up wanting to combine
two separate Sendlo accounts, that is **not implemented in backend** — do not build a frontend flow
implying it's possible.
