# API Reference

## Conventions that apply to every endpoint in every service

- **Base paths**: `auth-service` → `http://localhost:8015/api/v1`, `instagram-service` →
  `http://localhost:8016/api/v1`, `automation-service` → `http://localhost:8017/api/v1`.
  `webhook-service` (`:8018`) is Meta-only; not documented for frontend use beyond
  [§00 Overview](00-overview.md#35-webhook-service).
- **Envelope**: every response (success or failure, from every service) is shaped exactly:
  ```json
  {
    "success": true,
    "message": "Success",
    "data": { "...": "..." },
    "errors": [],
    "metadata": null
  }
  ```
  `metadata` is either `null` or `{request_id, page, page_size, total}` — in practice **no endpoint in
  this backend populates `page`/`page_size`/`total`** (there is no paginated endpoint — see
  [§10 Pagination](05-errors-realtime-pagination-uploads.md#10-pagination)). Always unwrap `data`, never
  assume the top-level response body *is* the resource.
- **Auth header**: `Authorization: Bearer <access_token>` on every endpoint marked "Authenticated"
  below. Missing/invalid/expired → `401`.
- **Content type**: `application/json` for request bodies, **except** four image uploads that take
  `multipart/form-data` with a `file` field: `POST /auth/me/avatar` (documented below),
  `POST /review/businesses/{id}/logo`, `POST /review/businesses/{id}/welcome-image` and
  `POST /gmb/locations/{id}/logo` (corrected 2026-10-03 — see
  [§8](05-errors-realtime-pagination-uploads.md#8-file-upload)).
- **Correlation id**: every response carries `X-Request-ID` (either echoed from your request if you
  sent one, or generated). Log/surface this in your own error reporting — it's the same id that
  threads through backend logs and RabbitMQ event `correlation_id`s for that request.
- **Rate limiting**: implemented as Redis fixed-window counters, IP-scoped, on specific endpoints only
  (noted per-endpoint below) — there is no global default rate limit applied to every route. A
  rate-limited request gets `429` with `RATE_LIMITED` semantics (see
  [§7 Error Handling](05-errors-realtime-pagination-uploads.md#7-error-handling)).
- **Retry guidance**: this backend has no `Retry-After` header on `429`/`5xx` responses. For `429`,
  use the window sizes documented per-endpoint below to size a client-side backoff. For `502`
  (`EXTERNAL_SERVICE_ERROR` — an upstream like Meta or Google failed) and `500`, a short exponential
  backoff (e.g. 1s/2s/4s, max 3 attempts) is reasonable for **idempotent GETs only**; do not
  auto-retry non-idempotent POSTs (login, register, send-triggering actions) without user-visible
  confirmation, since some of them (OTP request, automation create) are not safe to blindly repeat.

---

## auth-service

Base: `/api/v1/auth`

### Registration

#### `POST /register/start`

| | |
|---|---|
| Auth | None |
| Rate limit | 5 req / 60s per IP (`auth-register` scope) |

**Request body**
```ts
{
  name: string;          // 1–255 chars
  email?: string;        // valid email
  phone?: string;        // ≤32 chars, any format — normalized server-side to E.164
}
```
Exactly one of `email`/`phone` must be present — both or neither → `422`.

**Success — `201`**
```json
{ "success": true, "message": "Verification code sent",
  "data": { "registration_id": "3fa8...c1.9e2b...a4", "next_step": "verify_otp" } }
```

**Failure modes**: `422` (both/neither identifier, or malformed email/phone), `409` (`"An account with
this email already exists"` / `"...phone already exists"`), `429` (rate limit).

**Frontend notes**: `registration_id` is an opaque signed string (`"{uuid}.{hmac}"`) — treat it as a
black box, store it verbatim, never parse it. `next_step` is always `"verify_otp"` here.

---

#### `POST /register/resend-otp`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-otp` scope) |

```ts
// Request
{ registration_id: string; channel: "email" | "phone"; }
```
`channel` must be an identifier that already exists on this registration (i.e. don't call this for the
channel you haven't added yet via `add-identifier`).

**Success — `200`**: `{"success": true, "message": "Verification code sent", "data": null}`

**Failure**: `422` (`"No {channel} on this registration yet"`), `404` (registration expired/not found —
see [§01 Authentication](01-authentication.md#23-frontend-state-machine-recommendation)), `429` (resend
cooldown — 60s default — or daily quota).

---

#### `POST /register/verify-otp`

| | |
|---|---|
| Auth | None |
| Rate limit | none dedicated (shares whatever led here) |

```ts
// Request
{ registration_id: string; channel: "email" | "phone"; code: string; } // code: 1–16 chars
```

**Success — `200`**
```json
{ "success": true, "message": "Verified",
  "data": { "registration_id": "...", "next_step": "add_missing_identifier" | "set_password" } }
```

**Failure**: `401` (`"Incorrect code"` / `"Code expired or not found"`), `429` (`"Too many incorrect
attempts; request a new code"` — after `OTP_MAX_ATTEMPTS`, default 5), `404` (registration expired).

---

#### `POST /register/add-identifier`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-otp` scope) |

```ts
// Request
{ registration_id: string; email?: string; phone?: string; } // exactly one required
```

**Success — `200`**: `{"success": true, "message": "Verification code sent", "data": null}`

**Failure**: `422` (both/neither), `409` (this registration already has that channel, **or** that
identifier belongs to an existing account), `404` (registration expired).

---

#### `POST /register/set-password`

| | |
|---|---|
| Auth | None |
| Rate limit | none dedicated |
| Status code | `201` |

```ts
// Request
{
  registration_id: string;
  password: string;       // 8–128 chars, see password policy
  device_id?: string;     // ≤255 chars
  device_name?: string;   // ≤255 chars
}
```

**Success — `201`**: creates the account **and** logs in, in one call.
```json
{ "success": true, "message": "Account created",
  "data": { "access_token": "...", "refresh_token": "...", "token_type": "bearer", "expires_in": 900 } }
```

**Failure**: `422` (identifiers not both present/verified yet — see
[§01](01-authentication.md#22-endpoints-in-this-flow); or password doesn't meet policy), `404`
(registration expired).

**Frontend notes**: store both tokens immediately, transition auth state to logged-in, and route to
the app's home/onboarding — there is no separate "login" call needed after this.

---

### Login

#### `POST /login`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-login` scope) — **plus** a separate 10-failures/15-min per-identifier brute-force lock (see [§01](01-authentication.md#3-login-email-or-phone--password)) |

```ts
// Request
{
  identifier: string;     // email OR phone, 1–255 chars — backend infers which by presence of "@"
  password: string;       // 1–128 chars
  device_id?: string;
  device_name?: string;
}
```

**Success — `200`**
```json
{ "success": true, "message": "Login successful",
  "data": { "access_token": "...", "refresh_token": "...", "token_type": "bearer", "expires_in": 900 } }
```

**Failure**: `401 "Invalid credentials"` (unknown identifier, wrong password, or inactive account — all
identical, deliberately), `429` (either the IP rate limit or the per-identifier brute-force lock —
same status code, cannot be distinguished from the response alone).

---

#### `POST /google/callback`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-login` scope) |

```ts
// Request
{
  code: string;               // Google authorization code
  redirect_uri?: string | null; // sent to Google as-is; omitted/null → server's GOOGLE_REDIRECT_URI;
                                //   "" stays "" (native SDK serverAuthCode)
  code_verifier?: string;     // PKCE — mobile only. Omit entirely on web; never store this value.
  device_id?: string;
  device_name?: string;
}
```

`code_verifier` is additive — mobile apps generate a PKCE `code_verifier`/`code_challenge` pair,
send `code_challenge` to Google's authorization endpoint, then hand `code_verifier` here alongside
`code` so the backend can present it to Google's token endpoint. The web flow doesn't use PKCE and
must keep omitting this field — sending it changes nothing for web since Google only requires
`code_verifier` when the original authorization request carried a matching `code_challenge`.

**Success — `200`**: identical shape to `/login`:

```json
{
  "success": true,
  "message": "Login successful",
  "data": {
    "access_token": "<sendlo-access-jwt>",
    "refresh_token": "<sendlo-refresh-jwt>",
    "token_type": "bearer",
    "expires_in": 900
  },
  "errors": [],
  "metadata": null
}
```

`expires_in` = `ACCESS_TOKEN_EXPIRE_MINUTES × 60` (code default 15 min → 900; refresh tokens default to
30 days). Call `GET /me` next for the profile — no auth endpoint returns the user.

**Native mobile (backend ready, not yet verified end to end):** the native Google Sign-In SDK's
`serverAuthCode` goes to this same endpoint as
`{"code": "<serverAuthCode>", "redirect_uri": "", "device_id": "...", "device_name": "..."}` with no
`code_verifier`. Since 2026-10-14 the empty `redirect_uri` is forwarded to Google unchanged (before, it
was replaced by `GOOGLE_REDIRECT_URI`). Whether Google accepts the exchange still has to be confirmed
with the real OAuth clients on a device (see [Authentication §4](01-authentication.md#4-google-sign-in)).

**Failure**: `401` (invalid Google id_token — bad signature/issuer/audience/expiry, or no email claim;
**also** `401 "Invalid credentials"` when Google's email matches an existing account but Google does not
report that email as verified — no auto-link, see [Authentication §4.1](01-authentication.md#41-what-happens-server-side)),
`409 Conflict` (`"An account with this email already exists but is not yet verified"`, or a rare
`"Sign-in could not be completed. Please try again."` when a concurrent sign-up claimed the same email),
`502 EXTERNAL_SERVICE_ERROR` (Google's token endpoint failed or didn't return an `id_token`).

---

#### `POST /google/unlink`

| | |
|---|---|
| Auth | **Required** |

No request body.

**Success — `200`**: `{"success": true, "message": "Google account unlinked", "data": null}`

**Failure**: `422` (`"Set a password before unlinking your Google account"` or `"Add a verified
recovery identifier before unlinking..."`).

---

### Sign in with Apple

All three routes respond **`404`** (same body as an unknown route) unless `APPLE_SIGN_IN_ENABLED=true`
on auth-service. Behaviour and client flow: [Authentication §4A](01-authentication.md#4a-sign-in-with-apple-native-ios).
Error codes are in `errors[0].code`.

#### `POST /apple/callback`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-login` scope, shared with `/login` and `/google/callback`) |

```ts
// Request — unknown fields are rejected (422): the backend never accepts a client-supplied
// sub / email / email_verified / user_id; those come only from the verified identity token.
{
  identity_token: string;        // Apple identityToken (JWT), ≤ 8192 chars
  authorization_code: string;    // Apple authorizationCode, ≤ 1024 chars
  raw_nonce: string;             // 16–256 chars; Apple's request nonce must be sha256_hex(raw_nonce)
  full_name?: {                  // first authorization only; cosmetic
    given_name?: string | null;  // ≤ 100
    family_name?: string | null; // ≤ 100
  } | null;
  device_id?: string;
  device_name?: string;
}
```

**Success — `200`**: identical shape to `/login` (`TokenResponse`); the session's `login_method` is
`"APPLE"`.

```json
// Request (placeholders)
{
  "identity_token": "<apple-identityToken-jwt>",
  "authorization_code": "<apple-authorizationCode>",
  "raw_nonce": "<random-string-16-to-256-chars>",
  "full_name": { "given_name": "Ada", "family_name": "Lovelace" },
  "device_id": "<stable-device-uuid>",
  "device_name": "iPhone 15"
}

// 409 — new Apple ID, email already registered
{
  "success": false,
  "message": "An account with this email already exists. Sign in with your existing method, then link your Apple ID from your account's security settings.",
  "data": null,
  "errors": [{ "code": "ACCOUNT_LINK_REQUIRED", "message": "<same text>" }],
  "metadata": { "request_id": "<uuid>", "...": "..." }
}

// 422 — body validation (unknown field, size limit, missing field): no `code`, one entry per field
{
  "success": false,
  "message": "Validation failed",
  "data": null,
  "errors": [{ "field": "body.email", "message": "Extra inputs are not permitted", "type": "extra_forbidden" }],
  "metadata": { "request_id": "<uuid>", "...": "..." }
}
```

**Failure**:

| Status | `errors[0].code` | When |
|---|---|---|
| `401` | `INVALID_APPLE_CREDENTIAL` (`"Invalid Apple credential"`) | Bad signature / unknown key, wrong issuer or audience, expired or too old, nonce mismatch or missing, **replayed token**, or Apple rejected the authorization code (`invalid_grant`) |
| `401` | `UNAUTHORIZED` (`"Invalid credentials"`) | The Apple ID's account (or the account owning its email) is suspended or deleted |
| `409` | `ACCOUNT_LINK_REQUIRED` | New Apple ID whose email belongs to an existing account — never auto-merged |
| `422` | `APPLE_EMAIL_REQUIRED` | New Apple ID and the token carries no email Apple marks verified |
| `422` | `VALIDATION_ERROR` | Body validation (missing field, size limit, unknown field) |
| `429` | `RATE_LIMITED` | IP rate limit |
| `502` | `APPLE_PROVIDER_UNAVAILABLE` | Apple's keys/token endpoint unreachable or erroring; no account is created |

---

#### `POST /apple/link`

| | |
|---|---|
| Auth | **Required** |
| Rate limit | 10 req / 60s per IP (`auth-login` scope) |

```ts
{
  identity_token: string;
  authorization_code: string;
  raw_nonce: string;
  current_password?: string;   // required if the account has a password (step-up)
}
```

**Success — `200`**: `{"success": true, "message": "Apple ID linked", "data": null}` (also `200`, no-op,
if this exact Apple ID is already linked to the caller).

**Failure** (`403`, never `401`, so clients don't refresh-and-retry a one-time Apple credential):
`403 REAUTHENTICATION_REQUIRED` (wrong/missing `current_password`, or — password-less account — the
session is older than `APPLE_LINK_REAUTH_MAX_AGE_SECONDS`), `403 INVALID_APPLE_CREDENTIAL`,
`409 APPLE_ALREADY_LINKED` (the Apple ID belongs to another account, or a different Apple ID is
already linked here), `502 APPLE_PROVIDER_UNAVAILABLE`. `401` only for a missing/invalid Sendlo access
token.

---

#### `POST /apple/unlink`

| | |
|---|---|
| Auth | **Required** |

No request body. Revokes the stored Apple token with Apple, then removes the link.

**Success — `200`**: `{"success": true, "message": "Apple ID unlinked", "data": null}`

**Failure**: `422 APPLE_NOT_LINKED`, `422` (`"Set a password before unlinking your Apple ID"` — no
other sign-in method would remain — or `"Add a verified recovery identifier..."`),
`502 APPLE_PROVIDER_UNAVAILABLE` (Apple revocation failed; **nothing was changed**, retry later).

---

### Password reset / change

#### `POST /password/forgot`

| | |
|---|---|
| Auth | None |
| Rate limit | 10 req / 60s per IP (`auth-otp` scope) |

```ts
{ identifier: string; } // 1–255 chars
```

**Success — `200`** (always, regardless of whether the account exists):
`{"success": true, "message": "If an account exists, a verification code was sent", "data": null}`

**Failure**: `429` only (rate limit / OTP daily quota if the account does exist).

---

#### `POST /password/reset`

| | |
|---|---|
| Auth | None |
| Rate limit | none dedicated (protected transitively by the OTP verify's own attempt cap) |

```ts
{ identifier: string; code: string; new_password: string; } // new_password: 8–128 chars
```

**Success — `200`**: `{"success": true, "message": "Password reset. All devices have been logged out", "data": null}`
— **no tokens returned.** Redirect to login.

**Failure**: `401` (`"Code expired or not found"` — also returned, deliberately, if the identifier
simply doesn't exist, matching `forgot`'s no-enumeration behavior; also `"Incorrect code"`), `422`
(weak password), `429` (OTP attempt cap).

---

#### `POST /password/change`

| | |
|---|---|
| Auth | **Required** |

```ts
{ current_password: string; new_password: string; } // both 8–128 / 1–128 chars per schema
```

**Success — `200`**: `{"success": true, "message": "Password changed. Other devices have been logged out", "data": null}`
— caller's own session is **not** revoked; no new tokens needed.

**Failure**: `401 "Current password is incorrect"`, `422` (weak new password).

---

### Email / phone change (authenticated, OTP-gated)

#### `POST /email/change/start`

| Auth | Rate limit |
|---|---|
| Required | 10 req/60s per IP (`auth-otp`) |

```ts
{ new_email: string; } // valid email
```
**Success `200`**: `"Verification code sent to new email"`. **Failure**: `409` (email taken).

#### `POST /email/change/verify`
Auth required. `{ code: string; }` → **Success `200`**: `"Email updated"`. **Failure**: `422` (`"No
pending email change found"` — TTL 10 min elapsed), `401`/`429` (bad/exhausted code, same as OTP
elsewhere).

#### `POST /phone/change/start`

| Auth | Rate limit |
|---|---|
| Required | 10 req/60s per IP (`auth-otp`) |

```ts
{ new_phone: string; } // ≤32 chars
```
**Success `200`**: `"Verification code sent to new phone number"`. **Failure**: `409` (phone taken).

#### `POST /phone/change/verify`
Auth required. `{ code: string; }` → **Success `200`**: `"Phone number updated"`. **Failure**: `422`
(`"No pending phone change found"`), `401`/`429`.

---

### Sessions / login history

#### `GET /sessions`
Auth required. No params.

**Success `200`** — `data` is an **array**, unpaginated (see [§10 Pagination](05-errors-realtime-pagination-uploads.md#10-pagination)):
```ts
Array<{
  id: string;                 // UUID
  device_name: string | null;
  browser: string | null;     // parsed from User-Agent at login time
  os: string | null;
  login_method: string;       // "EMAIL_PASSWORD" | "PHONE_PASSWORD" | "GOOGLE" | "APPLE"
  created_at: string;         // ISO 8601
  last_seen_at: string | null;
  is_current: boolean;
}>
```

#### `POST /sessions/revoke-all`
Auth required. No body. **Success `200`**: `"All devices have been logged out"` — **including the
caller**; clear local tokens immediately after this call.

#### `GET /login-history`
Auth required. No params. `data` is an array, unpaginated, up to 50 most recent, newest first:
```ts
Array<{
  browser: string | null;
  os: string | null;
  login_method: string;
  created_at: string;
  last_seen_at: string | null;
  active: boolean;            // revoked_at is null
}>
```
No `id`, no `is_current` on this shape — it is not the same object as `/sessions`.

---

### Refresh / logout / profile

#### `POST /refresh`
Auth: none (the refresh token itself is the credential).
```ts
{ refresh_token: string; }
```
**Success `200`**: same `TokenResponse` shape as login — **always replace both stored tokens**.
**Failure**: `401` — `"Invalid or expired refresh token"`, `"Invalid refresh token"` (wrong token type
or missing `sid`), `"Session has been revoked"`, `"Refresh token reuse detected; session revoked"`
(see [§01 §6](01-authentication.md#6-refresh-token-rotation--reuse-detection) — all must be handled
identically: clear tokens, redirect to login).

#### `POST /logout`
Auth required. No body. **Success `200`**: `"Logged out"`. Idempotent.

#### `GET /me`
Auth required. No params.
```ts
// data:
{
  id: string;               // UUID
  name: string;
  email: string;
  phone: string | null;
  avatar_url: string | null; // NEW (Profile Management) — always Sendlo-hosted, see PATCH/POST below
  is_active: boolean;
  email_verified: boolean;
  phone_verified: boolean;
  google_linked: boolean;
  created_at: string;       // ISO 8601
}
```

#### `PATCH /me` — Profile Management (NEW)
Auth required. Body: `{ name: string(1-255) }`. Returns the updated `User` (same shape as `GET /me`).
`422` if the name is empty after trimming.

#### `POST /me/avatar` — Profile Management (NEW)
Auth required. `multipart/form-data`, field `file` (JPEG/PNG/WEBP, max 5MB). Server-side: decoded,
validated, downscaled to ≤1024×1024, re-encoded to WEBP, stored in MinIO — original bytes are never
persisted. Returns the updated `User` with a new `avatar_url`. `422` for anything that isn't a
genuinely valid image; `429` beyond 10 uploads/hour per IP.

#### `DELETE /me/avatar` — Profile Management (NEW)
Auth required. No body. Clears `avatar_url`/`avatar_source` and deletes the underlying object. Returns
the updated `User`.

There is no separate bio/social-links field or endpoint — profile data beyond name/avatar is still not
implemented in backend.

---

## instagram-service

Base: `/api/v1`

#### `POST /oauth/connect`

| Auth | Rate limit |
|---|---|
| Required | 10 req/60s per IP (`oauth-connect`) |

**Body** (optional): `{ platform?: "web" | "ios" | "android" }`, defaults to `"web"`. Determines where
`GET /oauth/callback` redirects the user once Meta's OAuth exchange completes — see below.

**Success `200`**:
```ts
{ authorization_url: string; } // redirect the user's browser here
```
Server-side this mints a CSRF `state` (`instagram.oauth_states`, expires in `OAUTH_STATE_EXPIRE_MINUTES`,
default 10 min, now tagged with `platform`) and returns Meta's OAuth dialog URL with that `state`
embedded. **Frontend must do a full browser redirect (or system browser / `WebView` on mobile) to
`authorization_url`** — this cannot be done via a background `fetch`, since Meta's own login/consent UI
has to render.

#### `GET /oauth/callback`

| Auth | Rate limit |
|---|---|
| **None** — this is Meta redirecting the user's browser, it cannot carry a Sendlo bearer token | 20 req/60s per IP (`oauth-callback`) |

> **Updated**: this endpoint now always issues an **HTTP 302 redirect** — it no longer returns JSON,
> and your frontend never calls it directly. Meta redirects here with `code`/`state` (success) or
> `error`/`error_description` (denial); the backend completes the whole OAuth exchange and account
> linking server-side (unchanged), then redirects the browser/app onward to a URL chosen by the
> `platform` recorded on `/oauth/connect` — never a client-supplied URL, and never carrying the OAuth
> code/token/an account id.

Redirect destinations (backend-configured, not overridable per-request):

| `platform` | Setting |
|---|---|
| `web` | `INSTAGRAM_CONNECT_WEB_REDIRECT_URL` |
| `ios` | `INSTAGRAM_CONNECT_IOS_REDIRECT_URL` |
| `android` | `INSTAGRAM_CONNECT_ANDROID_REDIRECT_URL` |

Redirect query params — a bare status flag, never OAuth material:

```ts
"?instagram=connected"
"?instagram=failed&reason=denied"                      // user declined consent
"?instagram=failed&reason=oauth_error"                  // any other Meta-side error
"?instagram=failed&reason=invalid_state"                // missing/invalid/expired/replayed state
"?instagram=failed&reason=account_type_not_supported"   // not a Business/Creator account
"?instagram=failed&reason=token_exchange_failed"        // Meta token exchange / Graph API call failed
"?instagram=failed&reason=instagram_already_connected"  // this Instagram account is actively connected to a different Sendlo user
"?instagram=failed&reason=account_limit_reached"        // caller is already at their plan's `accounts` limit — see Chapter 10
"?instagram=failed&reason=account_restricted"           // the Sendlo account is being deleted; nothing was exchanged or stored (H1)
"?instagram=failed&reason=temporarily_unavailable"      // the account's restriction state couldn't be confirmed; nothing exchanged — retry shortly
```

**Accounts being deleted (H1, 2026-11-24).** For an account with an open deletion request, or one being
deleted by an admin, `POST /oauth/connect`, `POST /accounts/{id}/refresh-profile` and
`POST /accounts/{id}/media/sync` answer **403** `errors[0].code = "ACCOUNT_RESTRICTED"`, and **503**
`TEMPORARILY_UNAVAILABLE` while that can't be confirmed (retry later). The callback redirects with the two
reasons above. Listing accounts and media, and disconnecting, keep working. See Chapter 15 §15.7.

**Ownership rule (new)**: one Instagram account can be actively connected to only one Sendlo user at a
time — connecting an account that's already connected elsewhere is rejected with
`reason=instagram_already_connected`, no account/user/workspace details included. Disconnecting
(`POST /accounts/{id}/disconnect`) frees it up for anyone to connect, same as before.

**Your frontend owns the actual redirect page** at whatever URL those settings point to — that page
reads `instagram`/`reason` off its own URL and calls `GET /instagram/status` to render real state. It
never receives or needs the OAuth `code` itself.

#### `GET /accounts`

> **Updated**: `facebook_page_id` has been **removed** from this response (Instagram OAuth no longer
> goes through a Facebook Page — see the update note under `POST /oauth/connect` above). Seven
> profile-enrichment fields were **added** — see [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md)
> for the full writeup.

Auth required. No params. `data`: array (unpaginated) of:
```ts
interface InstagramAccountResponse {
  id: string;                          // UUID
  instagram_user_id: string;
  username: string | null;
  account_type: "BUSINESS" | "MEDIA_CREATOR" | "PERSONAL" | null;
  name: string | null;                 // profile display name
  profile_picture_url: string | null;
  followers_count: number | null;
  media_count: number | null;
  biography: string | null;
  website: string | null;
  profile_refreshed_at: string | null; // ISO 8601 — when the seven fields above were last fetched from Meta
  connected: boolean;
  token_expires_at: string | null;     // ISO 8601
  created_at: string;
}
```
Includes **both connected and disconnected** accounts — filter client-side on `connected` if you only
want to show active ones (there's a separate endpoint, below, for "the one connected account" specifically).
The seven profile-enrichment fields are all best-effort/nullable (Meta doesn't guarantee any of them —
a connected account with `biography: null` is still fully functional) and refresh automatically on a
24h backend schedule, or on-demand via `POST /accounts/{account_id}/refresh-profile` below.

#### `POST /accounts/{account_id}/disconnect`
Auth required. Path param `account_id` (UUID). No body.
**Success `200`**: `"Instagram account disconnected"`. **Failure**: `404` if the account doesn't exist
or doesn't belong to the caller (same message either way — no enumeration of other users' accounts).

#### `POST /accounts/{account_id}/refresh-profile` — **new, not yet in this reference**

Auth required. Path param `account_id` (UUID). No body. On-demand re-fetch of the seven profile fields
(picture, followers, bio, name, website, media count) from Meta — the same refresh the 24h background
schedule performs automatically. Does **not** touch the OAuth access token itself (that's the fully
separate, backend-internal `token_refresh_worker`).

**Success `200`**: updated `InstagramAccountResponse`, `message: "Profile refreshed"`. **Failure**:
`404` not found / not owned by caller.

#### `POST /accounts/{account_id}/media/sync` — **new, not yet in this reference**

Auth required. Path param `account_id` (UUID). No body. Fetches new posts/reels/videos from Meta and
stores them locally (`instagram.creator_media`) — incremental: stops as soon as it reaches a
`platform_media_id` already stored, so a repeated call is cheap. First sync on a brand-new account
pages up to the latest 50 items.

**Success `200`**:
```ts
{ synced_count: number; items: CreatorMediaResponse[]; } // see CreatorMediaResponse below
```
`synced_count: 0` is a normal result once everything is already synced — not an error. **Failure**:
`404` not found / not owned.

#### `GET /accounts/{account_id}/media` — **new, not yet in this reference**

> **This is the only paginated list endpoint in the entire API.** Every other list endpoint in this
> reference is unpaginated — build real offset pagination/infinite-scroll specifically here.

Auth required. Path param `account_id` (UUID). Query params: `limit` (default 25, range 1–100),
`offset` (default 0). Reads Sendlo's own storage only — never calls Meta live (use
`POST .../media/sync` above to pull new items first).

**Success `200`**:
```ts
{ items: CreatorMediaResponse[]; total: number; }
```

#### `GET /media/{media_id}` — **new, not yet in this reference**

Auth required. Path param `media_id` (UUID). Single media item detail.

**Success `200`**: `CreatorMediaResponse`. **Failure**: `404` not found / not owned.

```ts
interface CreatorMediaResponse {
  id: string;                                              // UUID
  instagram_account_id: string;                            // UUID
  platform: "INSTAGRAM";                                   // modeled as a string for future non-Instagram platforms
  platform_media_id: string;
  caption: string | null;
  media_type: "IMAGE" | "VIDEO" | "CAROUSEL_ALBUM" | null;
  media_product_type: "FEED" | "REELS" | "STORY" | null;   // a Reel is media_product_type === "REELS", NOT media_type
  media_url: string | null;                                // temporary, expiring Meta CDN URL — see note below
  thumbnail_url: string | null;                             // temporary, expiring Meta CDN URL — see note below
  permalink: string | null;                                 // stable link to the post on instagram.com — never expires
  posted_at: string | null;                                 // ISO 8601 — when originally posted to Instagram
  like_count: number | null;
  comments_count: number | null;
  created_at: string;                                       // ISO 8601 — when Sendlo synced it, not when posted
}
```

> **`media_url`/`thumbnail_url` are temporary, expiring Meta CDN URLs — `permalink` is not.** A backend
> worker (`instagram-service`'s `media_url_refresh_worker`, ~20h cadence by default, entirely
> independent of the profile-refresh worker above) automatically re-fetches these two fields from Meta
> before they go stale, so a normal `GET .../media` call reflects a reasonably current URL without any
> frontend action. There is **no field in this response telling you when they were last refreshed** —
> don't persist `media_url`/`thumbnail_url` in a long-lived client cache (e.g. `AsyncStorage`, a local
> DB) expecting them to stay valid; re-fetch from this endpoint at render time (a normal React
> Query `staleTime` of a few minutes is fine) rather than treating a previously-fetched URL as
> permanent.

#### `GET /instagram/status`
Auth required. No params. **Not gated behind the capability dependency** (deliberately — you need to
be able to check this regardless of onboarding state).
```ts
interface InstagramStatusResponse {
  connected: boolean;
  username: string | null;
  account_type: string | null;
  token_valid: boolean;         // false if token_expires_at has passed
  webhook_subscribed: boolean;  // mirrors `connected` — no independent tracking of subscription success
}
```
**Frontend note**: `webhook_subscribed` is **not a real independent signal** — it always equals
`connected` server-side (there is no dedicated column tracking whether the Meta webhook-subscribe call
actually succeeded; subscribing happens unconditionally as part of connect). Don't build UI that
implies "connected but not receiving webhooks" as a distinguishable state — it isn't, today.

---

## automation-service

Base: `/api/v1/automation` — **every route below requires the capability gate** (see
[§01 §9](01-authentication.md#9-the-capability-gate)) in addition to a valid access token. A `403`
from any of these five endpoints most likely means a capability check failed, not an ownership issue —
check `errors[0].code` first.

`errors[0].code = "ACCOUNT_RESTRICTED"` (403) on `POST /automation`, `PATCH /automation/{id}`,
`POST /automation/{id}/workflow`, `POST /message-templates` and `PATCH /message-templates/{id}` means the
account is being deleted. `TEMPORARILY_UNAVAILABLE` (503) means that couldn't be confirmed; retry later. Reads,
deletes and the dry-run routes are unaffected (H1, 2026-11-24;
[Chapter 15 §15.7](15-account-deletion.md#157-restricted-accounts-on-other-services-routes-h1-2026-11-24)).

#### `POST /automation`
Auth + capability required. Status `201`.
```ts
// Request
{
  instagram_account_id: string;      // UUID — must be one of the caller's connected accounts (not validated for ownership server-side beyond being a UUID — see note below)
  keyword?: string;                  // 1–100 chars. Required for every match_type EXCEPT "ANY_COMMENT", where it's
                                      // optional and defaults server-side to the display label "Any comment" if omitted
                                      // (see Data Models § ANY_COMMENT) — it never affects matching for that mode.
  match_type?: "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX" | "ANY_COMMENT"; // default "CONTAINS"
  message_template: string;          // 1–4000 chars, supports {{username}} {{comment}} {{keyword}} {{link}}
  link?: string | null;              // ≤2048 chars
  priority?: number;                 // default 0, higher runs first among matches on the same account
  cooldown_seconds?: number;         // default 0 (no cooldown), must be ≥0
  max_triggers_per_user?: number | null; // default null (unlimited), must be ≥1 if set
  dry_run?: boolean;                 // default false — matched but never actually sends a DM
}
```
> **Note on `instagram_account_id`**: the request schema only validates it's a well-formed UUID; the
> service layer does not currently cross-check it against `instagram.instagram_accounts` (cross-service,
> no FK — see [§00](00-overview.md)). The frontend is responsible for only ever offering the user's own
> connected account IDs (from `GET /accounts`) in the picker — there is no server-side rejection today
> of a syntactically valid but foreign/nonexistent account id at automation-create time.

**Success `201`**: `AutomationResponse` (see [Data Models](03-data-models-and-types.md#automation)).

**Failure**: `422` (empty/too-long keyword, invalid REGEX pattern — `InvalidRegex`, message includes
the Python `re` compile error text), `409 Conflict` (an **active** automation on this
`instagram_account_id` already has this exact normalized keyword — see
[Data Models § Automation](03-data-models-and-types.md#automation) for what "normalized" means), `403`
if the caller is already at their plan's `automations` limit — see
[Chapter 10 § Usage & Plan Limits](10-usage-service.md#when-a-limit-is-hit--the-exact-error-shape-read-this-before-building-an-upgrade-prompt)
for the exact (non-standard) error body shape.

#### `GET /automation`
Auth + capability required. No params — **returns every one of the caller's automations, unpaginated,
unfiltered, unsorted-by-request** (server always orders `priority DESC, created_at ASC` — you cannot
request a different order). See [§10 Pagination](05-errors-realtime-pagination-uploads.md#10-pagination).

#### `GET /automation/{automation_id}`
Auth + capability required. `404 "Automation not found"` if it doesn't exist or isn't owned by the
caller (identical message either way).

#### `PATCH /automation/{automation_id}`
Auth + capability required. **Every field optional** — only fields actually present in the JSON body
are changed (`exclude_unset`, not merely falsy-check — sending `"link": null` explicitly **clears**
the link, while omitting `link` entirely **leaves it untouched**; same for `max_triggers_per_user`).
`{"extra": "forbid"}` — an unknown field in the body is a `422`, not silently ignored.
```ts
// Request — all optional
{
  keyword?: string;              // 1–100 chars. If omitted while switching match_type AWAY from
                                  // "ANY_COMMENT", the automation's existing stored keyword (which may be
                                  // the auto-generated "Any comment" label) is reused as-is — always send
                                  // a real keyword explicitly in that request instead (see Data Models § ANY_COMMENT).
  match_type?: "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX" | "ANY_COMMENT";
  message_template?: string;     // 1–4000 chars
  link?: string | null;
  priority?: number;
  cooldown_seconds?: number;     // ≥0
  max_triggers_per_user?: number | null; // ≥1 if not null
  dry_run?: boolean;
  enabled?: boolean;
}
```
**Success `200`**: updated `AutomationResponse`. **Failure**: `404`, `422` (same keyword/regex rules as
create), `409 Conflict` — **either** a duplicate-keyword collision **or** a concurrent-edit conflict
(`"This automation was modified concurrently; reload and try again"` — optimistic locking via a
`version` column; **the frontend cannot distinguish these two 409 causes from the response shape
alone** — on any `409` from PATCH, the safe universal response is to refetch
`GET /automation/{id}` and let the user re-apply their edit).

#### `DELETE /automation/{automation_id}`
Auth + capability required. **Soft delete** (sets `deleted_at`; the row is not physically removed, and
its keyword becomes reusable by a new automation on the same account). **Success `200`**: `"Automation
deleted"`, `data: null`. **Failure**: `404`.

---

## Health checks (all four services)

`GET /health` — **unversioned** (not under `/api/v1`), unauthenticated, on every service, at the
service's own root:

```json
{
  "success": true,
  "message": "ok",
  "data": {
    "status": "healthy",
    "service": "auth-service",
    "version": "0.1.0",
    "environment": "development",
    "dependencies": { "database": "healthy", "redis": "healthy", "rabbitmq": "healthy" }
  }
}
```
`message`/`data.status` become `"degraded"` if any dependency check fails, but the HTTP status is
still `200` either way — **do not treat this as a liveness signal by status code**, inspect
`data.status`. Not typically called by frontend application code; useful for an ops status page. Each
service checks only the dependencies it actually has (`webhook-service` checks
`database`+`redis`, not `rabbitmq`, since it never consumes; `automation-service`'s health check
checks only `database` — despite depending on Redis/RabbitMQ at runtime, its `health_check()`
implementation does not currently probe them).
