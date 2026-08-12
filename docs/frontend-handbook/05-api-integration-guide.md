# 5. Complete API Integration Guide

Every endpoint that exists in the Sendlo backend, documented to the same depth, in one consistent
template. **These are the only endpoints that exist.** If you need something not listed here, it is
not implemented — see [Chapter 18](18-not-implemented.md).

Conventions used throughout this chapter:
- All requests/responses are `application/json`.
- All responses are wrapped in the standard envelope (`{success, message, data, errors, metadata}`) —
  the "Response" blocks below show the **unwrapped `data`** unless noted.
- "Auth" = `Authorization: Bearer <access_token>` header required.
- Toast messages are **suggestions** consistent with the backend's own `message` field — you may use
  `message` verbatim or your own localized copy keyed by the endpoint + outcome.

---

## AUTH-SERVICE

### `POST /auth/register/start`

| | |
|---|---|
| **Purpose** | Begin registration with exactly one identifier (email or phone) |
| **Auth** | None |
| **Headers** | `Content-Type: application/json` |
| **Rate limit** | 5 req / 60s per IP |
| **Body** | `{ name: string(1-255), email?: string, phone?: string }` — exactly one of email/phone |
| **Params** | none |

**Success response (201)**
```json
{ "registration_id": "3fa8c1e2.9e2ba4f1c8", "next_step": "verify_otp" }
```

**Errors**: `422` both/neither identifier given; `409` identifier already registered; `429` rate limit.

**Frontend validation** (before submit): `name` non-empty; exactly one of email/phone filled — enforce
this with a segmented control ("email" vs "phone"), not two simultaneously-visible fields.

**State update**: `registrationStore.set({ registrationId, step: "AWAITING_OTP", pendingChannel })`.

**Cache strategy**: none — this is a mutation with no cached resource.

**Retry strategy**: do not auto-retry (it sends a real OTP each success). Let the user resubmit.

**Loading state**: button spinner on the submit button; disable the form during the request.

**Example request**
```ts
await auth.registerStart({ name: "Jane Creator", email: "jane@example.com" });
```

**React Query hook**
```ts
function useRegisterStart() {
  const setRegistration = useRegistrationStore((s) => s.start);
  return useMutation({
    mutationFn: auth.registerStart,
    onSuccess: (data, variables) => {
      setRegistration({ registrationId: data.registration_id, pendingChannel: variables.email ? "email" : "phone" });
    },
  });
}
```

**TypeScript interface**
```ts
interface RegisterStartInput { name: string; email?: string; phone?: string; }
interface RegistrationStep { registration_id: string; next_step: "verify_otp" | "add_missing_identifier" | "set_password"; }
```

**Example screen**: `RegisterScreen` — name + identifier-type toggle + one input. On success, navigate
to `OtpScreen`.

**Navigation after success**: → OTP verification screen.

**Toast**: none needed — the OTP screen itself is the confirmation.

---

### `POST /auth/register/resend-otp`

| | |
|---|---|
| **Purpose** | Re-send the OTP for a channel already on the registration |
| **Auth** | None |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | `{ registration_id: string, channel: "email" \| "phone" }` |

**Success (200)**: `null` data, `message: "Verification code sent"`.

**Errors**: `422` no such channel yet on this registration; `404` registration expired; `429` resend
cooldown (60s) or daily quota exceeded.

**Frontend validation**: disable the resend button; only enable after a **60-second** client-side
countdown matching the server cooldown.

**State update**: none beyond a local "last resent at" timestamp for the countdown.

**Retry strategy**: never auto-retry; this is user-initiated only.

**React Query hook**
```ts
function useResendOtp() {
  return useMutation({ mutationFn: auth.registerResendOtp });
}
```

**Toast**: `"Verification code sent"` on success; on `429`, show `"Please wait before requesting another code"` and re-arm the countdown from the current moment.

---

### `POST /auth/register/verify-otp`

| | |
|---|---|
| **Purpose** | Verify the OTP for one channel; advances the registration state machine |
| **Auth** | None |
| **Body** | `{ registration_id: string, channel: "email" \| "phone", code: string(1-16) }` |

**Success (200)**: `{ registration_id, next_step: "add_missing_identifier" | "set_password" }`

**Errors**: `401` incorrect or expired code; `429` too many incorrect attempts (max 5) — code is
discarded server-side, force a resend; `404` registration expired.

**Frontend validation**: 6-digit numeric input (see [Chapter 12](12-forms.md#otp)); disable submit until
6 digits entered.

**State update**: `registrationStore.setStep(next_step)`.

**React Query hook**
```ts
function useRegisterVerifyOtp() {
  const setStep = useRegistrationStore((s) => s.setStep);
  return useMutation({
    mutationFn: auth.registerVerifyOtp,
    onSuccess: (data) => setStep(data.next_step),
  });
}
```

**Example screen**: `OtpScreen` — on success with `next_step === "add_missing_identifier"`, navigate to
`AddIdentifierScreen`; on `"set_password"`, navigate to `SetPasswordScreen`.

**Toast**: none on success (navigation is the confirmation); inline error on failure, keep the code
field focused and cleared.

---

### `POST /auth/register/add-identifier`

| | |
|---|---|
| **Purpose** | Add the second (missing) identifier to an in-progress registration |
| **Auth** | None |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | `{ registration_id: string, email?: string, phone?: string }` — exactly one |

**Success (200)**: `null` data. **Errors**: `422` both/neither; `409` this registration already has that
channel, or the identifier belongs to another account; `404` expired.

**State update**: `registrationStore.setPendingChannel(channel)`, stay on step
`AWAITING_SECOND_IDENTIFIER` until the subsequent `verify-otp` call advances it.

**Navigation after success**: → `OtpScreen` again, now verifying the second channel.

---

### `POST /auth/register/set-password`

| | |
|---|---|
| **Purpose** | Create the account and log in, in one call |
| **Auth** | None |
| **Body** | `{ registration_id: string, password: string(8-128), device_id?: string, device_name?: string }` |

**Success (201)**: `{ access_token, refresh_token, token_type: "bearer", expires_in: 900 }`

**Errors**: `422` identifiers not both verified yet (shouldn't be reachable if you followed
`next_step`), or password fails policy (see [Chapter 12](12-forms.md#password)); `404` expired.

**Frontend validation**: mirror the password policy client-side (≥8 chars, ≥1 letter, ≥1 digit) before
submit.

**State update**: `authStore.setTokens(data)`; `registrationStore.reset()`; trigger `GET /me` to
populate the user profile.

**Cache strategy**: on success, invalidate/seed `qk.me`.

**React Query hook**
```ts
function useRegisterSetPassword() {
  const setTokens = useAuthStore((s) => s.setTokens);
  const resetRegistration = useRegistrationStore((s) => s.reset);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.registerSetPassword,
    onSuccess: (tokens) => {
      setTokens(tokens);
      resetRegistration();
      qc.invalidateQueries({ queryKey: qk.me });
    },
  });
}
```

**Navigation after success**: → Dashboard (or the onboarding/capability-gate screen if Instagram isn't
connected yet — see [Chapter 6](06-screen-flows.md)).

**Toast**: `"Account created"`.

---

### `POST /auth/login`

| | |
|---|---|
| **Purpose** | Authenticate with email-or-phone + password |
| **Auth** | None |
| **Rate limit** | 10 req / 60s per IP, **plus** a 10-failures/15-min per-identifier lock |
| **Body** | `{ identifier: string(1-255), password: string(1-128), device_id?: string, device_name?: string }` |

**Success (200)**: `TokenResponse` (same shape as above).

**Errors**: `401 "Invalid credentials"` (unknown identifier / wrong password / inactive account — all
identical); `429` (IP limit or brute-force lock — indistinguishable from the response).

**Frontend validation**: non-empty identifier and password; no client-side email/phone-format
enforcement needed (the backend accepts either transparently) beyond basic "not empty."

**State update**: `authStore.setTokens(data)`, then fetch `GET /me`.

**Cache strategy**: seed/invalidate `qk.me`, `qk.sessions` on success.

**Retry strategy**: never auto-retry — a 401 must surface to the user; a 429 must disable the submit
button with a message, not silently retry into a longer lock.

**Loading state**: button spinner; disable form.

**React Query hook**
```ts
function useLogin() {
  const setTokens = useAuthStore((s) => s.setTokens);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.login,
    onSuccess: (tokens) => {
      setTokens(tokens);
      qc.invalidateQueries({ queryKey: qk.me });
    },
    retry: false,
  });
}
```

**TypeScript interface**
```ts
interface LoginInput { identifier: string; password: string; device_id?: string; device_name?: string; }
interface TokenResponse { access_token: string; refresh_token: string; token_type: "bearer"; expires_in: number; }
```

**Example screen**: `LoginScreen`. **Navigation after success**: → Dashboard. **Toast**: none needed on
success (navigation is the confirmation); inline error banner on failure.

---

### `POST /auth/google/callback`

| | |
|---|---|
| **Purpose** | Exchange a Google authorization code for Sendlo tokens |
| **Auth** | None |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | `{ code: string, redirect_uri?: string, device_id?: string, device_name?: string }` |

**Success (200)**: `TokenResponse`.

**Errors**: `401` invalid Google id_token; `409` email belongs to an existing **unverified** account
(route the user to verify that account, don't retry Google sign-in); `502` Google's token endpoint
failed.

**State update / cache / hook**: identical pattern to `useLogin` above.

**Navigation after success**: → Dashboard, **or** → "add and verify your phone" if `GET /me` shows
`phone_verified: false` (near-certain for a first-time Google signup) — see
[Chapter 6](06-screen-flows.md#google-post-signup).

**Toast**: `"Login successful"`; on `409`, `"An account with this email already exists — please verify it first"`.

---

### `POST /auth/google/unlink`

| | |
|---|---|
| **Purpose** | Remove the linked Google identity from the current account |
| **Auth** | Required |
| **Body** | none |

**Success (200)**: `null`. **Errors**: `422` no password set yet, or no verified recovery identifier.

**Frontend validation**: hide/disable this action entirely unless `GET /me` shows `google_linked: true`
**and** the user is known to have a password (there is no direct `has_password` field — see
[Chapter 9](09-typescript-models.md) for the workaround: treat a successful non-Google login as proof, or
just attempt the action and handle the `422`).

**Cache strategy**: invalidate `qk.me` on success.

**Toast**: `"Google account unlinked"`; on `422`, `"Set a password before unlinking your Google account"`.

---

### `POST /auth/password/forgot`

| | |
|---|---|
| **Purpose** | Request a password-reset OTP |
| **Auth** | None |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | `{ identifier: string(1-255) }` |

**Success (200), always**: `message: "If an account exists, a verification code was sent"` — **do not**
branch UI on whether you believe the account exists; always show this exact message regardless.

**Errors**: `429` only.

**Toast**: show the success message verbatim, always, on every 200.

---

### `POST /auth/password/reset`

| | |
|---|---|
| **Purpose** | Complete a password reset with the OTP |
| **Auth** | None |
| **Body** | `{ identifier: string, code: string(1-16), new_password: string(8-128) }` |

**Success (200)**: `null` — **no tokens returned.** **Errors**: `401` bad/expired code; `422` weak
password; `429` too many incorrect attempts.

**State update**: none (no tokens to store) — **navigate to the login screen**, do not attempt to
auto-login.

**Toast**: `"Password reset. All devices have been logged out"`.

---

### `POST /auth/password/change`

| | |
|---|---|
| **Purpose** | Change password while authenticated |
| **Auth** | Required |
| **Body** | `{ current_password: string, new_password: string(8-128) }` |

**Success (200)**: `null`. Current session **stays valid** — no new tokens needed, no logout. **Errors**:
`401` current password wrong; `422` weak new password.

**Cache strategy**: invalidate `qk.sessions` (other devices were revoked server-side).

**Toast**: `"Password changed. Other devices have been logged out"`.

---

### `POST /auth/email/change/start` / `POST /auth/email/change/verify`

| | |
|---|---|
| **Purpose** | Change the account's email, OTP-verified |
| **Auth** | Required |
| **Rate limit** (`start` only) | 10 req / 60s per IP |
| **Body (`start`)** | `{ new_email: string }` |
| **Body (`verify`)** | `{ code: string(1-16) }` |

**Success (`start`, 200)**: `null`, `message: "Verification code sent to new email"`.
**Success (`verify`, 200)**: `null`, `message: "Email updated"`.

**Errors**: `start` → `409` email already taken. `verify` → `422` no pending change found (10-minute
window elapsed — restart from `start`); `401`/`429` bad/exhausted code.

**Cache strategy**: invalidate `qk.me` after `verify` succeeds.

---

### `POST /auth/phone/change/start` / `POST /auth/phone/change/verify`

Identical shape to email change, substituting `new_phone: string` / phone OTP. This is the endpoint
pair used for the **Google-signup-with-no-phone** onboarding step (see [Chapter 4 §4.4](04-authentication-guide.md#44-google-sign-in)).

---

### `GET /auth/sessions`

| | |
|---|---|
| **Purpose** | List the caller's currently active login sessions ("your devices") |
| **Auth** | Required |
| **Params** | none |

**Success (200)**: `Session[]` (unpaginated — see [Chapter 9](09-typescript-models.md)).

**Cache strategy**: `staleTime: 0` — always refetch on screen focus; this is a security-sensitive list
the user expects fresh, especially right after revoking a device.

**React Query hook**
```ts
function useSessions() {
  return useQuery({ queryKey: qk.sessions, queryFn: auth.getSessions, staleTime: 0 });
}
```

**Example screen**: `SessionsScreen` — list with "this device" label on the `is_current: true` row, a
disabled revoke button on that row, and a single "log out everywhere" action at the bottom.

**Loading state**: skeleton rows (see [Chapter 11](11-loading-states.md)). **Empty state**: not
realistically empty (the caller always has at least the current session) — no dedicated empty state
needed.

---

### `POST /auth/sessions/revoke-all`

| | |
|---|---|
| **Purpose** | Log out every device, **including the caller** |
| **Auth** | Required |
| **Body** | none |

**Success (200)**: `null`. **State update**: this immediately invalidates the **caller's own** session
— clear `authStore`, clear the entire React Query cache, navigate to login, exactly like a manual
logout. **Do not** just invalidate `qk.sessions` and stay on the page.

**Toast**: show `"All devices have been logged out"` on the login screen after redirecting, not before.

---

### `GET /auth/login-history`

| | |
|---|---|
| **Purpose** | Recent login activity (up to 50), including inactive sessions |
| **Auth** | Required |

**Success (200)**: `LoginHistoryEntry[]` — **different shape from `Session`**, no `id`, no
`is_current`, has `active: boolean` instead.

**Cache strategy**: `staleTime: 60_000` (low-stakes, cacheable briefly).

**Example screen**: `SecurityActivityScreen` — a read-only audit list, each row showing device/browser/
OS/method/timestamp and an "active"/"ended" badge.

---

### `POST /auth/refresh`

| | |
|---|---|
| **Purpose** | Rotate the refresh token for a new access/refresh pair |
| **Auth** | None (the refresh token itself is the credential) |
| **Body** | `{ refresh_token: string }` |

**Success (200)**: `TokenResponse` — **always overwrite both stored tokens.**

**Errors**: `401` for every failure mode (expired, revoked, wrong type, or **reuse detected**) — treat
all of them identically: hard logout, no retry, no distinguishing UI.

**This is never called directly from a component** — it lives exclusively inside
`services/refresh.ts`'s single-flight mutex (see [Chapter 8](08-api-layer.md) and
[Chapter 4 §4.7–4.8](04-authentication-guide.md#47-token-refresh-rotation-and-reuse-detection)).

---

### `POST /auth/logout`

| | |
|---|---|
| **Purpose** | Revoke only the current session |
| **Auth** | Required |
| **Body** | none |

**Success (200)**: `null`. Idempotent. **State update**: clear `authStore`, clear React Query cache,
navigate to login.

**Toast**: `"Logged out"` shown on the login screen post-redirect.

---

### `GET /auth/me`

| | |
|---|---|
| **Purpose** | The authenticated user's own profile — the **only** profile-read endpoint in the system |
| **Auth** | Required |

**Success (200)**
```json
{
  "id": "b6b2...", "name": "Jane Creator", "email": "jane@example.com", "phone": "+919876543210",
  "avatar_url": "http://localhost/avatars/b6b2.../3f9a....webp",
  "is_active": true, "email_verified": true, "phone_verified": true, "google_linked": false,
  "created_at": "2026-01-15T09:00:00Z"
}
```
`avatar_url` is `null` until the user either logs in via Google (with a Google picture set) or uploads
one themselves. **Always a Sendlo-hosted URL** (served through Nginx's `/avatars/` proxy in front of
MinIO) — never a raw Google CDN URL, even when the picture originally came from Google (see Profile
Management below for why).

**Cache strategy**: `staleTime: 5 * 60_000` (5 min) — rarely changes mid-session.

**React Query hook**
```ts
function useMe() {
  return useQuery({ queryKey: qk.me, queryFn: auth.getMe, staleTime: 5 * 60_000 });
}
```

### `PATCH /auth/me` — Profile Management

| | |
|---|---|
| **Purpose** | Update the authenticated user's display name |
| **Auth** | Required |
| **Body** | `{ name: string(1-255) }` — extra fields rejected (`422`) |

**Success (200)**: the updated `User` (same shape as `GET /me`). **Errors**: `422` if the name is
empty after trimming.

**Cache strategy**: on success, `qc.setQueryData(qk.me, data)`.

### `POST /auth/me/avatar` — Profile Management

| | |
|---|---|
| **Purpose** | Upload/replace the authenticated user's profile picture |
| **Auth** | Required |
| **Body** | `multipart/form-data`, field name `file` — JPEG/PNG/WEBP, **max 5MB** |

The uploaded image is decoded, validated, downscaled to at most 1024×1024, and re-encoded to WEBP
server-side — **the original file bytes are never stored**. Any file that isn't a genuinely decodable
JPEG/PNG/WEBP image is rejected with `422`, regardless of its extension or `Content-Type` header.

**Success (200)**: the updated `User`, with a new `avatar_url`. The previous avatar object (whether it
came from a prior upload or a Google sync) is deleted server-side once the new one is stored.

**Rate limit**: 10 uploads/hour per IP (`429` beyond that) — coarser than most endpoints since this one
downloads/decodes/re-encodes a file server-side.

**Frontend behavior**: use a real `<input type="file" accept="image/jpeg,image/png,image/webp">` +
`FormData` — client-side MIME/size hints are UX only, the backend re-validates independently. Show a
spinner during upload (this can take longer than a typical JSON request) and update the cached `User`
optimistically-then-reconciled once the response lands.

### `DELETE /auth/me/avatar` — Profile Management

Removes the current avatar (`avatar_url`/`avatar_source` both reset to `null`) and deletes the
underlying MinIO object. No body. Returns the updated `User`.

---

## INSTAGRAM-SERVICE

### `POST /oauth/connect`

> **Updated**: Instagram OAuth now uses **Instagram Login (Business Login for Instagram)**, not the
> previous Facebook Login for Business flow. `authorization_url` now points at `instagram.com`, not
> `facebook.com` — there is **no Facebook Page picker step anywhere in this flow anymore**. Whichever
> Instagram account the user logs into and authorizes directly becomes the connected account. If your
> onboarding copy/screenshots reference "select your Facebook Page," update them — see
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md) for
> the full writeup.

| | |
|---|---|
| **Purpose** | Start the Instagram OAuth flow — returns Meta's authorization URL |
| **Auth** | Required |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | `{ platform?: "web" \| "ios" \| "android" }` — defaults to `"web"` if omitted |

> **Updated**: `platform` is new. It records which client started the flow, purely so `GET
> /oauth/callback` knows which app to send the user back to once Meta redirects to the backend — it
> does not change anything about auth/consent scopes. Web callers can omit it entirely (defaults to
> `"web"`); Expo apps must pass `"ios"`/`"android"` explicitly.

**Success (200)**: `{ authorization_url: string }`.

**Frontend behavior**: this is **not** a background fetch-and-done action — you must perform a **full
browser redirect** (web) or open a **system browser / in-app browser** (mobile, e.g.
`expo-web-browser`'s `openAuthSessionAsync`) to `authorization_url`. A background XHR cannot render
Meta's own login/consent screen.

**Loading state**: button spinner between tapping "Connect Instagram" and the redirect firing.

**React Query hook**
```ts
function useConnectInstagram(platform: "web" | "ios" | "android") {
  return useMutation({
    mutationFn: () => instagram.connect({ platform }),
    onSuccess: ({ authorization_url }) => { window.location.href = authorization_url; /* or WebBrowser.openAuthSessionAsync on Expo */ },
  });
}
```

---

### `GET /oauth/callback`

| | |
|---|---|
| **Purpose** | Meta redirects the user's browser here after consent |
| **Auth** | **None** — Meta cannot carry a Sendlo bearer token |
| **Rate limit** | 20 req / 60s per IP |
| **Params (query)** | `code`, `state` (success path) or `error`, `error_description` (denial path) |

> ### Updated: this endpoint now ALWAYS issues an HTTP 302 redirect — it never returns JSON.
> Your app does **not** call this endpoint directly and never sees its response body — Meta's browser
> redirect lands here, the backend completes the *entire* OAuth exchange and account-linking
> server-side (unchanged from before), then 302s the browser/app onward to a URL your app owns. You
> never receive the OAuth `code`, and you never need to — the connection is already complete by the
> time your app is redirected to.

**Where it redirects to** (chosen by the `platform` sent to `/oauth/connect`, via a small
backend-configured mapping — never a client-supplied URL):

| `platform` | Destination |
|---|---|
| `web` | `INSTAGRAM_CONNECT_WEB_REDIRECT_URL` (e.g. `https://app.sendlo.com/instagram/callback`) |
| `ios` / `android` | `INSTAGRAM_CONNECT_IOS_REDIRECT_URL` / `INSTAGRAM_CONNECT_ANDROID_REDIRECT_URL` — currently both `sendlo://instagram/callback` (see [Chapter 15 §15.3](15-mobile-integration.md#153-instagram-oauth-expo)) |

**Query params on the redirect** — a minimal status flag only, never the OAuth code/token/any account
identifier:

| Outcome | Redirect query |
|---|---|
| Success | `?instagram=connected` |
| User denied consent | `?instagram=failed&reason=denied` |
| Other Meta error | `?instagram=failed&reason=oauth_error` |
| `state` missing/invalid/expired/already used | `?instagram=failed&reason=invalid_state` |
| Account isn't a Business/Creator account | `?instagram=failed&reason=account_type_not_supported` |
| Token exchange / Graph API failure after Meta redirected | `?instagram=failed&reason=token_exchange_failed` |
| **New**: Instagram account already actively connected to a different Sendlo user | `?instagram=failed&reason=instagram_already_connected` |
| **New**: caller is already at their plan's `accounts` limit | `?instagram=failed&reason=account_limit_reached` |

> This replaces the previous "none of your Facebook Pages have a linked Instagram Business account"
> case — same `reason=account_type_not_supported`, different underlying check (a **direct** check on
> the authorizing account itself, no Page in this flow anymore).

> **New — ownership rule**: one Instagram account can be actively connected to only one Sendlo user at
> a time. If a *different* Sendlo user tries to connect an Instagram account that's currently
> connected elsewhere, the attempt is rejected with `reason=instagram_already_connected` — show
> something like "This Instagram account is already connected to another Sendlo account" with no
> further detail (the backend never reveals which account/workspace holds it). Once the original owner
> disconnects it (`POST /accounts/{id}/disconnect`), anyone can connect it — this is unchanged and
> already worked before this update.

> **New — plan limit**: connecting past the caller's plan `accounts` limit is rejected with
> `reason=account_limit_reached` — show an upgrade prompt (e.g. "You've reached your plan's connected
> account limit — upgrade to connect more"), not a generic error. See
> [the integration reference's Usage & Plan Limits chapter](../frontend-integration/10-usage-service.md)
> for the equivalent JSON error shape everywhere else this same limit type is enforced.

**Your app owns the actual redirect page** (`/instagram/callback` on web, the `sendlo://` deep link on
mobile) — it reads `instagram`/`reason` off its own URL, then calls `GET /instagram/status` (already
polled elsewhere in the app) to render the real current state. It never needs to call `/oauth/callback`
itself.

**State update on success**: invalidate `qk.instagramStatus`, `qk.instagramAccounts`.

**Example screen**: `InstagramCallbackScreen` — shows a spinner while `GET /instagram/status` resolves,
then either "Connected!" with a continue button, or a `reason`-specific failure message with a "try
again" button back to `useConnectInstagram`.

---

### `GET /accounts`

> **Updated**: `facebook_page_id` has been removed (Instagram OAuth no longer goes through a Facebook
> Page — see the note under `POST /oauth/connect` above and
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md)).
> Seven profile-enrichment fields were added — see the updated `InstagramAccount` shape in
> [Chapter 9](09-typescript-models.md).

| | |
|---|---|
| **Purpose** | List the user's Instagram accounts, connected and disconnected |
| **Auth** | Required |

**Success (200)**: `InstagramAccount[]` (unpaginated) — now includes `name`, `profile_picture_url`,
`followers_count`, `media_count`, `biography`, `website`, `profile_refreshed_at`, all best-effort/
nullable (Meta doesn't guarantee any of them; a connected account with `biography: null` is still fully
functional). They refresh automatically on a schedule (24h default, backend-internal) and on-demand via
`POST /accounts/{id}/refresh-profile` below.

**Cache strategy**: `staleTime: 30_000`.

**React Query hook**
```ts
function useInstagramAccounts() {
  return useQuery({ queryKey: qk.instagramAccounts, queryFn: instagram.listAccounts, staleTime: 30_000 });
}
```

**Example screen**: `InstagramAccountsScreen` — filter client-side on `connected` to separate active
from historical rows; each active row has a "Disconnect" action. Show the new profile fields (picture,
name, followers) on the card, with a "Refresh" icon calling the new endpoint below.

---

### `POST /accounts/{account_id}/disconnect`

| | |
|---|---|
| **Purpose** | Disconnect one of the user's Instagram accounts |
| **Auth** | Required |
| **Params (path)** | `account_id: string (UUID)` |
| **Body** | none |

**Success (200)**: `null`. **Errors**: `404` not found / not owned by caller.

**Cache strategy**: invalidate `qk.instagramStatus`, `qk.instagramAccounts` on success.

**Toast**: `"Instagram account disconnected"`. Confirm with a dialog before calling — this is
destructive to the automation pipeline for that account (any automations tied to it stop firing).

---

### `POST /accounts/{account_id}/refresh-profile` — new

| | |
|---|---|
| **Purpose** | On-demand re-fetch of profile fields (picture, followers, bio, name, website, media count) |
| **Auth** | Required |
| **Params (path)** | `account_id: string (UUID)` |
| **Body** | none |

**Success (200)**: updated `InstagramAccount`, `message: "Profile refreshed"`. **Errors**: `404` not
found/not owned. Does **not** touch the access token (that's the fully automatic, backend-internal
`token_refresh_worker` — unrelated to this call).

**Cache strategy**: `setQueryData` the affected row in `qk.instagramAccounts`, or just invalidate the
whole list.

**React Query hook**
```ts
function useRefreshProfile(accountId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => instagram.refreshProfile(accountId),
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.instagramAccounts }),
  });
}
```

**Toast**: `"Profile refreshed"`.

---

### `POST /accounts/{account_id}/media/sync` — new

| | |
|---|---|
| **Purpose** | Fetch new posts/reels/videos from Meta and store them locally — incremental, cheap to call repeatedly |
| **Auth** | Required |
| **Params (path)** | `account_id: string (UUID)` |
| **Body** | none |

**Success (200)**: `{ synced_count: number, items: CreatorMedia[] }`. `synced_count: 0` is a normal
result once everything is already synced — not an error, don't show a failure toast for it. First sync
on a brand-new account pages up to the latest 50 items; every sync after that only pulls what's new
(stops as soon as it reaches an already-stored item). **Errors**: `404` not found/not owned.

**Cache strategy**: invalidate the account's media list query on success.

---

### `GET /accounts/{account_id}/media` — new

> **This is the one paginated list endpoint in the entire product.** Every other list endpoint in this
> handbook is unpaginated (see [Chapter 18 §18.13](18-not-implemented.md#1813-pagination-all-lists)) —
> build real offset pagination/infinite-scroll specifically here, nowhere else.

| | |
|---|---|
| **Purpose** | List locally-synced media for an account — reads Sendlo's own storage, never calls Meta live |
| **Auth** | Required |
| **Params (query)** | `limit` (default 25, 1–100), `offset` (default 0) |

**Success (200)**: `{ items: CreatorMedia[], total: number }`.

**React Query hook**
```ts
function useMediaList(accountId: string, { limit = 25, offset = 0 } = {}) {
  return useQuery({
    queryKey: ["instagram", "media", accountId, offset],
    queryFn: () => instagram.listMedia(accountId, { limit, offset }),
    staleTime: 30_000,
  });
}
```

---

### `GET /media/{media_id}` — new

| | |
|---|---|
| **Purpose** | Single media item detail |
| **Auth** | Required |
| **Params (path)** | `media_id: string (UUID)` |

**Success (200)**: `CreatorMedia`. **Errors**: `404` not found/not owned.

**Frontend note**: identify a Reel via `media_product_type === "REELS"` — **not** `media_type`, which
is only ever `"IMAGE" | "VIDEO" | "CAROUSEL_ALBUM"` and never distinguishes a Reel from a regular video
post.

> **`media_url`/`thumbnail_url` are temporary, expiring Meta CDN URLs — new, not previously documented
> here.** `permalink` is unaffected (a stable page link). A dedicated backend worker
> (`media_url_refresh_worker`, ~20h cadence, separate from the 24h profile-refresh cadence above)
> automatically re-fetches both URLs before they go stale, so a normal `GET .../media` response reflects
> a reasonably current URL with zero frontend action required. **There is no `media_url_refreshed_at` (or
> similar) field in the API response** — the refresh timestamp is backend-internal only. Do not persist
> `media_url`/`thumbnail_url` in a long-lived client cache (`AsyncStorage`, a local DB, disk image cache
> keyed indefinitely) expecting them to remain valid across app sessions — treat them as good only for
> the lifetime of the screen/query that fetched them, and re-fetch (a `staleTime` of a few minutes on the
> media-list query is enough) rather than reusing an old value.

---

### `GET /instagram/status`

| | |
|---|---|
| **Purpose** | The single "is Instagram connected and healthy" signal for the whole app |
| **Auth** | Required (not capability-gated — always callable regardless of onboarding state) |

**Success (200)**
```json
{ "connected": true, "username": "janecreator", "account_type": "BUSINESS", "token_valid": true, "webhook_subscribed": true }
```

`webhook_subscribed` always mirrors `connected` — it is **not an independent signal**; don't build UI
implying "connected but not receiving events" as a distinguishable state.

**Cache strategy**: `staleTime: 0`, with **conditional polling** — poll every 3–5s **only** while
`connected !== true` (i.e., only on the connect/onboarding screen, right after redirecting the user out
to Meta and back), stop immediately once `connected: true`, and cap at ~2 minutes with a manual
"check again" fallback.

**React Query hook**
```ts
function useInstagramStatus() {
  return useQuery({
    queryKey: qk.instagramStatus,
    queryFn: instagram.getStatus,
    refetchInterval: (query) => (query.state.data?.connected ? false : 4000),
  });
}
```

---

## AUTOMATION-SERVICE

> Every `/automation/*` endpoint below requires **both** a valid access token **and** passing the
> capability gate (see [Chapter 4 §4.11](04-authentication-guide.md#capability-gates)). A `403` here is
> almost always a capability failure, not an ownership issue — check `errors[0].code` first.
> `/message-templates/*` (below) is **not** capability-gated.
>
> ### ⚠️ A full workflow-builder engine now exists — see `WORKFLOW_ENGINE_INTEGRATION.md`
> A complete multi-step automation engine (visual workflow builder: SEND_DM / PUBLIC_REPLY /
> HIDE_COMMENT / WAIT_FOR_MESSAGE steps, with inbound-DM and button-tap handling) is real and in
> production. It adds **7 more endpoints** (`POST`/`GET /automation/{id}/workflow`,
> `GET /automation/builder/options`, `POST /automation/workflow/analyze`, `POST /automation/test`,
> `GET /automation/media-status`) plus two new `Automation` fields (`instagram_media_id`, `media_scope`)
> covered in full, dedicated detail in
> [`../WORKFLOW_ENGINE_INTEGRATION.md`](../WORKFLOW_ENGINE_INTEGRATION.md) (one level up from this
> handbook) — read that document before building any automation-creation or media-gallery screen. The
> 5 endpoints below are still accurate for the legacy single-message path, now with two additive fields.

### `POST /automation`

| | |
|---|---|
| **Purpose** | Create a keyword → DM automation rule |
| **Auth + capability** | Required |
| **Body** | see below |

```ts
interface AutomationCreateInput {
  instagram_account_id: string;               // UUID — from GET /accounts, must be the user's own
  keyword?: string;                            // 1-100 chars. Required for every match_type EXCEPT "ANY_COMMENT",
                                                // where it's optional and defaults to the label "Any comment" if
                                                // omitted — see Chapter 9's ANY_COMMENT note.
  match_type?: "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX" | "ANY_COMMENT"; // default CONTAINS
  message_template: string;                    // 1-4000 chars, supports {{username}} {{comment}} {{keyword}} {{link}}
  link?: string | null;                        // ≤2048 chars
  instagram_media_id?: string | null;           // NEW — CreatorMedia.platform_media_id; presence scopes this rule to one post (media_scope becomes SPECIFIC_MEDIA server-side) — see WORKFLOW_ENGINE_INTEGRATION.md §3
  priority?: number;                            // default 0
  cooldown_seconds?: number;                    // default 0, ≥0
  max_triggers_per_user?: number | null;        // default null (unlimited), ≥1 if set
  dry_run?: boolean;                            // default false
}
```

**Success (201)**: `Automation` — now also includes `instagram_media_id`, `media_scope`, `workflow_id`,
`workflow_version` (see [Chapter 9](09-typescript-models.md)).

**Errors**: `422` empty/oversized keyword, or invalid REGEX pattern (message includes the Python regex
compiler's error text — display it verbatim, it's specific and actionable); `409` an **active**
automation on this account already has this exact keyword (after case/diacritic-insensitive
normalization — `"Link"` and `" link "` collide) — uniqueness is scoped separately per `ALL_MEDIA` vs.
per-`instagram_media_id`, so the same keyword can be reused across different specific posts.

**Frontend validation**: keyword 1–100 chars; message template 1–4000 chars; if `match_type ===
"REGEX"`, attempt a client-side `new RegExp(pattern)` compile check before submit to catch obviously
broken patterns early (the backend is the authority, but this saves a round trip). If
`match_type === "ANY_COMMENT"`, hide/disable the keyword input entirely (it's optional and doesn't
affect matching) and warn about priority ordering if the account has other enabled automations — see
Chapter 9's `ANY_COMMENT` note for the exact contract and copy.

**Cache strategy**: invalidate `qk.automations` on success.

**React Query hook**
```ts
function useCreateAutomation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: automation.create,
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.automations }),
  });
}
```

**Example screen**: `CreateAutomationScreen` — Instagram account picker (from
`useInstagramAccounts`), keyword input, match-type selector, message template textarea with a live
placeholder-substitution preview, optional link field, advanced section (priority/cooldown/max
triggers/dry-run toggle).

**Navigation after success**: → automation detail or back to the list.

**Toast**: `"Automation created"`.

---

### `GET /automation`

| | |
|---|---|
| **Purpose** | List all of the caller's automations |
| **Auth + capability** | Required |
| **Params (query)** | `instagram_media_id?: string` — NEW, optional filter to just the automation(s) scoped to one specific post |

**Success (200)**: `Automation[]` — **unpaginated**, server-ordered `priority DESC, created_at ASC`
(not client-sortable via any param — re-sort the fetched array client-side if you want a different
order in the UI).

**Cache strategy**: `staleTime: 30_000`.

> For bulk "which of these media items already have an automation" lookups (e.g. badges across a media
> grid), use `GET /automation/media-status` instead of calling this once per item — see
> `WORKFLOW_ENGINE_INTEGRATION.md` §3.

**Example screen**: `AutomationListScreen` — list with an enable/disable toggle per row (optimistic,
see [Chapter 7](07-state-management.md#optimistic-updates)), a "+ Create" FAB/button, and an empty
state for zero automations.

---

### `GET /automation/{automation_id}`

| | |
|---|---|
| **Purpose** | Fetch one automation's full detail |
| **Auth + capability** | Required |
| **Params (path)** | `automation_id: string (UUID)` |

**Success (200)**: `Automation`. **Errors**: `404` not found / not owned.

**Cache strategy**: `staleTime: 30_000`, key `qk.automation(id)`.

---

### `PATCH /automation/{automation_id}`

| | |
|---|---|
| **Purpose** | Partially update an automation |
| **Auth + capability** | Required |
| **Body** | all fields optional — **only send fields that changed** |

```ts
interface AutomationUpdateInput {
  keyword?: string; match_type?: MatchType; message_template?: string;
  link?: string | null;                    // explicit null CLEARS it; omit to leave untouched
  priority?: number; cooldown_seconds?: number;
  max_triggers_per_user?: number | null;   // explicit null CLEARS it (unlimited); omit to leave untouched
  dry_run?: boolean; enabled?: boolean;
}
```

**Success (200)**: updated `Automation`. **Errors**: `404`; `422` (same keyword/regex rules as create);
`409` — **either** a duplicate-keyword collision **or** a concurrent-edit (optimistic-locking) conflict,
**indistinguishable from the response alone**. On any `409` here, the universally-safe response is:
refetch `GET /automation/{id}`, show a "this was changed elsewhere, please review" banner, and let the
user re-apply their edit against fresh data.

> **Switching `match_type` away from `"ANY_COMMENT"`**: always send a real `keyword` in the same PATCH
> request. If omitted, the automation's current stored value (possibly the auto-generated `"Any comment"`
> label) is reused as the new keyword — require a real keyword input in the UI before submitting this
> particular mode change.

**Frontend rule**: never send a field you didn't intend to change — an unrelated field accidentally
included as `null` (e.g. `link: null` when the user never touched the link field) will silently clear
it. Build your form diffing to only include actually-edited fields in the PATCH body.

**Cache strategy**: `setQueryData(qk.automation(id), updated)` + invalidate `qk.automations`.

**Optimistic update example** (toggling `enabled` — the most common single-field PATCH):
```ts
function useToggleAutomationEnabled(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (enabled: boolean) => automation.update(id, { enabled }),
    onMutate: async (enabled) => {
      await qc.cancelQueries({ queryKey: qk.automation(id) });
      const previous = qc.getQueryData<Automation>(qk.automation(id));
      qc.setQueryData(qk.automation(id), (old?: Automation) => old && { ...old, enabled });
      return { previous };
    },
    onError: (_err, _vars, ctx) => ctx?.previous && qc.setQueryData(qk.automation(id), ctx.previous),
    onSettled: () => qc.invalidateQueries({ queryKey: qk.automation(id) }),
  });
}
```

---

### `DELETE /automation/{automation_id}`

| | |
|---|---|
| **Purpose** | Soft-delete an automation |
| **Auth + capability** | Required |
| **Body** | none |

**Success (200)**: `null`. **Errors**: `404`.

**Frontend behavior**: confirm with a dialog before calling (destructive-feeling, even though soft
deleted server-side — there is no "undo" or restore endpoint exposed to the frontend). On success,
invalidate `qk.automations` and navigate back to the list.

**Toast**: `"Automation deleted"`.

---

### Message Templates — new, standalone (not capability-gated)

> A reusable, named message-template library. **Still not wired to the legacy `Automation.message_template`
> field** — there is no `template_id` field on an automation, so creating a template doesn't let you
> reference it from the automation-create form. Build this as its own "template library" section, not
> as a selector inside automation-create. Full detail:
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md).
>
> **It IS wired into the newer Workflow Builder**, though: a `SEND_DM`/`PUBLIC_REPLY` workflow step can
> set `config.template_id` to one of these templates instead of typing `config.message_template`
> directly — see `WORKFLOW_ENGINE_INTEGRATION.md` §8/§10 for the step-config shape and builder UX.

#### `POST /message-templates`

| | |
|---|---|
| **Purpose** | Create a reusable message template |
| **Auth** | Required — **no capability gate** (a creator can draft templates before finishing Instagram connection) |
| **Body** | `{ name: string(1-255), type?: "DM" \| "PUBLIC_REPLY" \| "GENERIC", content: string(1-4000) }` — `type` defaults `"GENERIC"` |

**Success (201)**: `MessageTemplate` (see [Chapter 9](09-typescript-models.md)). **Errors**: `422` —
empty/oversized name or content, or an unknown `{{variable}}` token in `content` (one `errors[]` entry
per bad token, e.g. `{"field": "content", "message": "unknown_variable:foo"}`); `403` if the caller is
already at their plan's `message_templates` limit — see the
[USAGE-SERVICE section](#usage-service) below for the exact error body shape (it does not carry the
`errors[0].code` field you'd normally check first).

**Frontend validation**: mirror the five allowed tokens client-side —
`{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`, `{{creator_name}}` — and flag any other
`{{token}}` before submit.

**Cache strategy**: invalidate the templates list on success.

#### `GET /message-templates`
List the caller's templates, unpaginated, newest first.

#### `GET /message-templates/{template_id}`
Detail. `404` if not found/not owned.

#### `PATCH /message-templates/{template_id}`
All fields optional (`name`, `type`, `content`) — only send what changed (`{"extra": "forbid"}`, an
unknown field is `422`). **Errors**: `404`; `422` (same name/content/variable rules as create); `409` —
optimistic-concurrency conflict, same `version`-column mechanism and same refetch-and-reapply handling
as `PATCH /automation/{id}`.

#### `DELETE /message-templates/{template_id}`
Soft delete. `404` if not found/not owned.

**`variables` on the response is server-computed, read-only** — extracted from `content` at
create/update time, de-duplicated, first-occurrence order. Never send it in a request body (it isn't in
the request schema at all).

---

## PAYMENT-SERVICE

> Real, implemented billing — Razorpay-based ("Payment Service 2.0"). **Not gated to anything else in
> the product** (see [Chapter 1 §1.6](01-project-overview.md#16-service-responsibilities-frontend-relevant-summary)):
> automation creation does not currently require an active subscription. Every route below except the
> Razorpay webhook and the operational `GET /billing/health` requires `Authorization: Bearer
> <access_token>`. For architecture diagrams (payment/webhook/worker flow, the subscription state
> machine) and the database schema, see
> [`docs/frontend-integration/08-payment-service.md`](../frontend-integration/08-payment-service.md#architecture) —
> this chapter stays in this file's own per-endpoint hook/example format instead of duplicating those
> diagrams here.

### `GET /plans`

| | |
|---|---|
| **Purpose** | The single catalog endpoint powering pricing, comparison, upgrade, and billing pages (Payment Service 2.0.1) |
| **Auth** | Required |
| **Params** | none |

**Success (200)**: `PlanCatalog` (`{ features: FeatureCatalogEntry[], plans: CatalogPlanEntry[] }` — see
[Chapter 9](09-typescript-models.md)). `plans` always includes two **synthesized, non-purchasable**
entries alongside every real seeded row:
- **Free** (`id: null`) — no real `Plan` row exists for Free; its `limits`/`features` mirror
  `GET /plans/current`'s free-tier defaults.
- **Enterprise** (`id: null`, `customizable: true`, `display.cta: "CONTACT_SALES"`) — also never a real
  row (a placeholder price would be a real, checkoutable charge — `Plan.amount` is non-nullable).

`features` is a small server-provided `{key, label, icon}` list so the frontend never hardcodes feature
display copy or maintains its own icon lookup table for a comparison matrix.

**Frontend rule, not optional**: render every plan's action button off `display.cta`/`display
.button_text`, never off `slug`/`name`/`id === null`. `cta` is `"BUY_NOW" | "START_TRIAL" |
"CONTACT_SALES" | "COMING_SOON"` — this is what keeps the pricing page free of `if slug ===
"enterprise"`-style branches, and it's also your `id === null` check: never call `POST /checkout/order`
for an entry whose `id` is `null`.

**Cache strategy**: `staleTime: 5 * 60_000` (plans change rarely; there is no plan-authoring API at
all — rows are seeded by a backend operational script, not created through any endpoint).

**React Query hook**
```ts
function usePlanCatalog() {
  return useQuery({ queryKey: qk.planCatalog, queryFn: payment.listPlans, staleTime: 5 * 60_000 });
}
```

**Example screen**: `PricingScreen` / `BillingPlansScreen` — a card per plan (real, Free, and
Enterprise all render the same way, driven by `display`), `cta`-driven action button per card, and a
comparison matrix built by iterating `features` × `plans`.

---

### `GET /plans/{plan_id}`

| | |
|---|---|
| **Purpose** | Fetch one plan's detail |
| **Auth** | Required |
| **Params (path)** | `plan_id: string (UUID)` |

**Success (200)**: `Plan`. **Errors**: `404` if not found or not active.

---

### `GET /plans/current`

| | |
|---|---|
| **Purpose** | The caller's current plan's `limits`/`features` in one call — or free-tier defaults if they have no subscription |
| **Auth** | Required |

**Success (200)**: `{ plan: string, limits: Record<string, number>, features: Record<string, boolean | string> }`
— `plan` is a display name (`"Gold"`, or `"Free"` for a user with no subscription), never 404s. Combine
with automation-service's/instagram-service's own list endpoints (`GET /automation`, `GET /accounts`) to
show "12 of 50 automations used" — **payment-service does not track usage counts**, only the caps.

**Cache strategy**: `staleTime: 5 * 60_000`, invalidate alongside `qk.subscription` on any successful
checkout/change-plan/cancel mutation.

---

### `GET /billing/status`

| | |
|---|---|
| **Purpose** | Single-call answer to "what should I show this user after login" — the billing portal's entry point |
| **Auth** | Required |

**Success (200)**: never 404s, even for a Free user:
```ts
{
  payment_pending: boolean,
  subscription_status: SubscriptionStatus | "NONE",
  renewal_mode: "AUTO" | "MANUAL" | null,
  next_billing: string | null,
  plan: Plan | null,          // same shape GET /plans returns, or null for a Free user
}
```
No `can_use_platform` field — billing does not gate anything in the product today (see the callout
above); don't build a paywall UI around this response. Prefer this over composing `GET /subscription` +
`GET /plans/{id}` yourself for a billing-summary screen — one request instead of two, and it never 404s.

**Cache strategy**: `staleTime: 30_000`; invalidate on any checkout/cancel/resume/change-plan mutation
success.

---

### `POST /checkout/order`

| | |
|---|---|
| **Purpose** | Start a checkout — creates a Razorpay **order** (one-time plans, and MANUAL first-purchase) or a Razorpay **subscription** (AUTO recurring plans), depending on the plan's `billing_interval` and the chosen `renewal_mode` |
| **Auth** | Required |
| **Headers** | `Idempotency-Key` (optional, strongly recommended — see below) |
| **Rate limit** | 10 req / 60s per IP (`checkout` scope) |
| **Body** | `{ plan_id: string (UUID), renewal_mode?: "AUTO" \| "MANUAL" }` — **no amount field.** The backend always derives amount/currency from the referenced plan row; a client can never influence what gets charged. `renewal_mode` only matters for `MONTHLY`/`YEARLY` plans and defaults to `"AUTO"` (a real Razorpay Subscription, auto-debited). `"MANUAL"` is pay-once-then-renew-yourself — no Razorpay mandate is created at all; see `POST /subscription/manual-renew` below. |

**Success (201)** — shape depends on `checkout_type`:
```ts
// One-time plan, or MANUAL renewal_mode (billing_interval: "ONE_TIME", or MONTHLY/YEARLY + renewal_mode: "MANUAL")
{
  checkout_type: "order",
  razorpay_key_id: string,
  plan: Plan,
  order_id: string,        // Razorpay order_xxx — hand this to Razorpay Checkout.js in order_id mode
  payment_id: string,      // Sendlo's own Payment UUID — poll GET /checkout/session/{payment_id} with this
  amount: number,           // paise
  currency: string,         // "INR"
}

// AUTO renewal_mode, recurring plan (billing_interval: "MONTHLY" | "YEARLY")
{
  checkout_type: "subscription",
  razorpay_key_id: string,
  plan: Plan,
  subscription_id: string,           // Sendlo's own subscription UUID — poll GET /checkout/session/{subscription_id}
  provider_subscription_id: string,  // Razorpay sub_xxx — hand this to Razorpay Checkout.js in subscription_id mode
  short_url: string,                 // FALLBACK ONLY — see below, do not redirect here by default
  status: "PENDING",                 // always PENDING at this point — no webhook has confirmed anything yet
}
```

**Errors**: `404 PlanNotFound` (deleted/deactivated/nonexistent plan id); `409 SubscriptionAlreadyExists`
(the user already has a non-terminal — `PENDING`/`TRIAL`/`ACTIVE`/`PAST_DUE` — subscription, whichever
`renewal_mode`; only one is allowed at a time); `409 CheckoutInProgress` (a duplicate request for the
same `plan_id` arrived while the first was still being created — see idempotency note below);
`409 RenewalModeNotAllowed` (Payment Service 2.0.1 — the requested `renewal_mode` isn't permitted for
this plan; check `GET /plans`'s `allow_auto_subscription`/`allow_manual_payment` on the target plan
before showing that mode's button, rather than offering it unconditionally); `502` if Razorpay's API
call itself fails.

**Idempotency — read this before wiring the "Subscribe"/"Pay" button**: send a client-generated
`Idempotency-Key` header (any stable string per checkout attempt — a UUID generated once per button
click is fine). If omitted, the backend falls back to a **plan-scoped** key
(`auto:{plan_id}`), which means **two rapid clicks on the same plan will collide and return the exact
same cached order/subscription rather than double-charging** — this is a safety net, not a replacement
for disabling the button on click. A **different** plan_id is unaffected by any previous key. The
response is cached server-side (Redis, 24h TTL by default) keyed by `(user_id, idempotency_key)`, so a
retried identical request after a network blip returns the same checkout artifacts instead of creating
a second charge attempt.

**Frontend validation**: `plan_id` must come from `GET /plans` — there is no other way to discover a
valid one.

**State update / cache strategy**: no query to invalidate yet at this point — the subscription/payment
only becomes "real" after the user completes Razorpay's widget and the webhook lands (see the flow
below). Invalidate `qk.subscription`, `qk.payments`, `qk.billingStatus` **after** `GET
/checkout/session/{id}` reports a terminal state, not immediately on this call's response.

**React Query hook**
```ts
function useCreateCheckout() {
  return useMutation({
    mutationFn: (input: { planId: string; renewalMode?: "AUTO" | "MANUAL"; idempotencyKey: string }) =>
      payment.createCheckout(input),
    retry: false,
  });
}
```

**Example screen flow — both checkout types now stay in-app via Checkout.js** (Payment Service 2.0's
fix for the old "subscription checkout redirects to Razorpay and never comes back" dead end — do not
reintroduce a `short_url` redirect as the primary path):
```ts
const checkout = useCreateCheckout();
const router = useRouter();

async function handleSubscribeClick(planId: string, renewalMode: "AUTO" | "MANUAL" = "AUTO") {
  const idempotencyKey = crypto.randomUUID();
  const result = await checkout.mutateAsync({ planId, renewalMode, idempotencyKey });

  const isOrder = result.checkout_type === "order";
  const rzp = new window.Razorpay({
    key: result.razorpay_key_id,
    ...(isOrder
      ? { order_id: result.order_id, amount: result.amount, currency: result.currency }
      : { subscription_id: result.provider_subscription_id }),
    handler: async (rzpResponse: RazorpayHandlerResponse) => {
      // 1. Verify the widget's own callback signature — instant, writes nothing but a marker.
      await payment.verifyCheckout({
        razorpay_payment_id: rzpResponse.razorpay_payment_id,
        razorpay_signature: rzpResponse.razorpay_signature,
        ...(isOrder
          ? { razorpay_order_id: rzpResponse.razorpay_order_id }
          : { razorpay_subscription_id: rzpResponse.razorpay_subscription_id }),
      });
      // 2. Route to a success/failure page that polls GET /checkout/session/{id} — see below.
      const sessionId = isOrder ? result.payment_id : result.subscription_id;
      router.push(`/billing/processing?sessionId=${sessionId}`);
    },
    modal: { ondismiss: () => { /* user closed the widget — no charge occurred */ } },
  });
  rzp.open();
}
```

**Critical accuracy note**: Razorpay's client-side `handler` firing is **not** proof that a payment
succeeded — it only means the widget completed its interaction, and `POST /checkout/verify` (step 1
above) only confirms the callback's signature, not that anything activated. The real state transition
happens asynchronously via Razorpay's webhook → `payment-service`'s outbox worker →
`PaymentSucceededEvent`/`SubscriptionActivatedEvent`. Build your success/failure screen on `GET
/checkout/session/{id}` (below), not on this `handler` callback.

---

### `POST /checkout/verify`

| | |
|---|---|
| **Purpose** | Verify Razorpay Checkout.js's own callback signature the instant the widget closes, so the success page can show "confirming…" immediately instead of a blank screen |
| **Auth** | Required |
| **Body** | `{ razorpay_payment_id: string, razorpay_signature: string, razorpay_order_id?: string, razorpay_subscription_id?: string }` — exactly one of `razorpay_order_id`/`razorpay_subscription_id`, matching whichever mode the widget was opened in |

**Success (200)**: `{ verified: true }`. **Errors**: `403` on an invalid signature; `404` if the
referenced order/subscription doesn't belong to the caller.

**Writes nothing except an internal `client_verified_at` marker — it never activates anything.** Safe to
call repeatedly (idempotent). Always call this immediately when the widget's `handler` fires, before
navigating to the success/failure page.

---

### `GET /checkout/session/{id}`

| | |
|---|---|
| **Purpose** | The endpoint to build your post-checkout success/failure screen on directly |
| **Auth** | Required |
| **Params (path)** | `id: string` — the `payment_id` from an `"order"`-type checkout response, or the `subscription_id` from a `"subscription"`-type one |

**Success (200)**:
```ts
{
  state: "CREATED" | "VERIFYING" | "PENDING" | "PAID" | "FAILED" | "EXPIRED" | "CANCELLED",
  payment: { id: string, amount: number, currency: string } | null,   // populated for the order path
  subscription: Subscription | null,                                  // populated for the subscription path
  failure_reason: string | null,
  retry_allowed: boolean,   // server-computed — see below
}
```
**Errors**: `404` if `id` doesn't belong to the caller.

**Poll this** (e.g. every 1.5–2s, capped at a reasonable timeout like 30–60s) until `state` leaves
`CREATED`/`PENDING`/`VERIFYING`. Build your UI purely off the `state` enum, not booleans derived from it.
`retry_allowed` is server-computed — **don't infer a "Retry" button just because `state === "FAILED"`**;
a subscription-backed session is never retryable through this endpoint even in a failure-adjacent state,
only a one-time/MANUAL-renewal payment is (see `POST /payments/{id}/retry` below).

**Example screen flow**:
```ts
function useCheckoutSession(sessionId: string) {
  return useQuery({
    queryKey: qk.checkoutSession(sessionId),
    queryFn: () => payment.getCheckoutSession(sessionId),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      const terminal = state === "PAID" || state === "FAILED" || state === "EXPIRED" || state === "CANCELLED";
      return terminal ? false : 1500;
    },
  });
}

// on the success/failure screen:
// state === "PAID"   -> "Payment Successful — <plan> Activated" + "Go to Dashboard"
// state === "FAILED" -> "Payment Failed — <failure_reason>" + a Retry action if retry_allowed
```

---

### `GET /subscription`

| | |
|---|---|
| **Purpose** | The caller's current (non-terminal) subscription |
| **Auth** | Required |

**Success (200)**: `Subscription` — now including `renewal_mode`, `grace_until`, `pending_plan_id`.
**Errors**: `404 SubscriptionNotFound` if the user has never subscribed, or their only subscription(s)
are `CANCELLED`/`EXPIRED` (a terminal subscription is not "current" — treat a 404 here as "show the
pricing page," not as an error state).

**Cache strategy**: `staleTime: 0` while on a billing-related screen (poll after checkout, see above);
otherwise a normal `staleTime: 30_000` elsewhere in the app (e.g. a small "Pro plan" badge in a nav bar).

**React Query hook**
```ts
function useSubscription() {
  return useQuery({
    queryKey: qk.subscription,
    queryFn: payment.getSubscription,
    retry: (failureCount, error) => (error as ApiError).status !== 404 && failureCount < 1,
  });
}
```

`status` is one of `"PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED"` — see
[Chapter 9](09-typescript-models.md) for what each means. `PAST_DUE` no longer means immediately
inactive: while `grace_until` (if set) is still in the future, the subscription is still fully entitled
— show a "renewal issue, grace ends <date>" nudge rather than a hard paywall. For an `AUTO` subscription
there is still no self-service "update payment method" — the only remedies are waiting for Razorpay's
own retries or cancel + re-subscribe. For a `MANUAL` subscription, `POST /subscription/manual-renew`
(below) is the actual remedy — surface that action instead.

---

### `POST /subscription/manual-renew`

| | |
|---|---|
| **Purpose** | Renew a `renewal_mode: "MANUAL"` subscription before or after its `current_period_end` (while still within `grace_until`) |
| **Auth** | Required |
| **Body** | none — always renews the current plan; use `POST /subscription/change-plan` to renew onto a different plan |

**Success (201)**: same `checkout_type: "order"` shape `POST /checkout/order` returns — hand it to
Checkout.js the same way (`order_id` mode). **Errors**: `409 ManualRenewalNotApplicable` if the caller's
subscription is `renewal_mode: "AUTO"`; `404` if the caller has no current subscription at all.

**Frontend rule**: only show a "Renew now" button when `GET /subscription` shows `renewal_mode ===
"MANUAL"`. Renewing before the current period ends extends `current_period_end` from the existing end
date, not from "now" — no paid-for time is lost, so there's no downside to renewing early once this
button is shown.

---

### `POST /subscription/change-plan`

| | |
|---|---|
| **Purpose** | Upgrade or downgrade between paid plans |
| **Auth** | Required |
| **Body** | `{ plan_id: string (UUID), effective?: "immediate" \| "next_cycle" }` — `effective` defaults to `"next_cycle"` |

**Success (200)** — shape depends on `effective`:
```ts
// next_cycle (default) — nothing to pay now, applies automatically at the next renewal
{ effective: "next_cycle", subscription: Subscription, checkout: null }

// immediate — upgrade-only, charged at the new plan's full price right now (no proration credit)
{ effective: "immediate", subscription: null, checkout: CheckoutResponse }  // same shape POST /checkout/order returns
```
**Errors**: `409 PlanChangeNotAllowed` if `effective: "immediate"` is requested for anything that isn't
a strict upgrade (a downgrade can never be immediate — always next-cycle), if `plan_id` matches the
current plan, or if the target plan is `ONE_TIME`; `404` if the caller has no current subscription.

**Frontend UX rule**: offer both timing options for an upgrade ("Upgrade now" vs. "Upgrade at next
renewal"); for a downgrade, only offer `next_cycle` — don't show an "immediate" option for a downgrade
at all, rather than letting the user pick it and then showing the 409. When `effective === "immediate"`
and `checkout` comes back non-null, open Checkout.js with it exactly like a fresh `POST /checkout/order`
response — for an AUTO subscription this is a brand-new mandate authorization (the old Razorpay
subscription was already cancelled server-side), so don't special-case this as "just a payment," treat
it as a full checkout flow through `GET /checkout/session/{id}` same as any other.

---

### `POST /subscription/cancel`

| | |
|---|---|
| **Purpose** | Cancel the current subscription |
| **Auth** | Required |
| **Body** | `{ cancel_at_period_end?: boolean }` — **default `true`** |

**Success (200)**: updated `Subscription`.
- `cancel_at_period_end: true` (default) — the subscription keeps working until its current paid period
  ends; only a local flag flips immediately (`status` does **not** change to `CANCELLED` yet). Message:
  `"Subscription will cancel at period end"`.
- `cancel_at_period_end: false` — cancels **immediately** with Razorpay; `status` becomes `CANCELLED`
  right away. Message: `"Subscription cancelled"`.

**Errors**: `404 SubscriptionNotFound`; `409 SubscriptionAlreadyTerminal` (already `CANCELLED`/`EXPIRED`
— nothing to cancel).

**Frontend UX rule**: default your "Cancel subscription" button to the period-end behavior
(`cancel_at_period_end: true`) — this is what users expect from "cancel my subscription" in virtually
every consumer SaaS, and it's the field's own server-side default. Only expose the immediate-cancel
option behind an explicit "cancel immediately instead" secondary action, with a confirm dialog stating
they lose remaining paid access right now.

**Cache strategy**: `setQueryData(qk.subscription, updated)`.

---

### `POST /subscription/resume`

| | |
|---|---|
| **Purpose** | Undo a scheduled (`cancel_at_period_end: true`) cancellation |
| **Auth** | Required |
| **Body** | none |

**Success (200)**: updated `Subscription` (`cancel_at_period_end: false` again). **Errors**: `404`;
`409 SubscriptionAlreadyTerminal` (too late — the period already ended and the subscription is now
genuinely `CANCELLED`/`EXPIRED`; a new subscription via checkout is required instead); a generic `409
"No pending cancellation to resume"` if `cancel_at_period_end` wasn't set in the first place (button
should be hidden/disabled in this state — don't rely on the error for this case).

**Frontend rule**: only show a "Resume" action when `GET /subscription` shows
`cancel_at_period_end: true` **and** `status` is still non-terminal — this button should not be visible
otherwise.

---

### `GET /payments`

| | |
|---|---|
| **Purpose** | The caller's payment history (one-time orders and every subscription billing-cycle charge) |
| **Auth** | Required |

**Success (200)**: `Payment[]` (unpaginated).

**Cache strategy**: `staleTime: 30_000`, plus a one-time poll right after a checkout widget closes (see
above) until the expected row's `status` becomes `CAPTURED`/`FAILED`.

---

### `GET /payments/{payment_id}`

| | |
|---|---|
| **Purpose** | One payment's detail |
| **Auth** | Required |
| **Params (path)** | `payment_id: string (UUID)` |

**Success (200)**: `Payment`. **Errors**: `404 PaymentNotFound` (not found or not owned).

---

### `POST /payments/{payment_id}/retry`

| | |
|---|---|
| **Purpose** | Retry a `FAILED` one-time or MANUAL-renewal payment |
| **Auth** | Required |
| **Params (path)** | `payment_id: string (UUID)` — the failed payment |

**Success (201)**:
```ts
{ payment_id: string, checkout: CheckoutResponse }  // checkout is the exact same shape POST /checkout/order returns
```
`payment_id` at the top level is the **original** failed payment (reference/audit only) — the new
payment to actually track through `GET /checkout/session/{id}` is `checkout.payment_id`.

**Errors**: `409 PaymentNotRetryable` if the payment isn't `FAILED`, or its subscription is no longer the
caller's current one. **Not available for an AUTO subscription's failed renewal charge** — that's
Razorpay's own retry/dunning schedule, not something triggerable on demand; only show a "Retry payment"
button for a `FAILED` one-time order or a `FAILED` MANUAL-renewal payment.

**Frontend rule**: treat the response exactly like a fresh `POST /checkout/order` result — open
Checkout.js with `checkout`, then follow the same verify → poll `GET /checkout/session/{checkout.payment_id}`
flow as any other checkout.

---

### `GET /invoices`

| | |
|---|---|
| **Purpose** | The caller's invoice history — a read-only mirror of Razorpay's own Invoice objects |
| **Auth** | Required |

**Success (200)**: `Invoice[]` (unpaginated). `invoice_url` links to Razorpay's own hosted
invoice/receipt page — **there is no Sendlo-generated PDF or invoice numbering**; `provider_invoice_number`
is Razorpay's value, stored verbatim.

**Example screen**: `InvoiceHistoryScreen` — a simple list, each row linking out to `invoice_url`.

---

### `POST /webhook/razorpay` — **not called by any frontend, documented for completeness only**

Razorpay calls this server-to-server, verified via `X-Razorpay-Signature`. No `Authorization` header.
Always returns `200` immediately with no business logic run inline (mirrors `webhook-service`'s own
design) — every state transition described above happens asynchronously afterward, in
`payment-service`'s outbox worker. Never call this from a client app; it will not do anything useful
(there is nothing for it to verify without a genuine Razorpay-signed body).

---

## ANALYTICS-SERVICE

> **New section.** An earlier revision of this handbook said no analytics endpoint existed anywhere.
> That's no longer true — full details, every response shape, and every edge case are documented at
> exhaustive depth in
> [`docs/frontend-integration/09-analytics-service.md`](../frontend-integration/09-analytics-service.md);
> this section is the same content at handbook-integration depth. **Read the linked chapter's
> "Data freshness" section before building a single chart** — this API is hourly-aggregated, not
> realtime, and `period=today` reads back empty until tomorrow.

Base path `/api/v1/analytics` (dev: `http://localhost:8020/api/v1`). Every route requires
`Authorization: Bearer <access_token>`, scoped strictly to the caller's own data (there is no
`workspace_id` param anywhere — it's always taken from the verified JWT). Shared query params on every
`GET` below except `metric-definitions`: `period` (`today | yesterday | last_7_days | last_30_days |
this_week | last_week | this_month | last_month | custom`, default `last_7_days`) and, only for
`period=custom`, `date_from`/`date_to` (both required together, `YYYY-MM-DD`). An unknown `period` or an
incomplete `custom` range returns `422`.

### `GET /overview`

| | |
|---|---|
| **Purpose** | Dashboard KPI card row — messages, automation executions, workflow completions/failures (each with growth vs. previous period), followers/media counts (latest-in-period gauges), plus a derived completion-rate percentage |
| **Auth** | Required |

**Success (200)**: see `OverviewResponse` in [Chapter 9's data models](../frontend-integration/09-analytics-service.md#data-models).

---

### `GET /messaging`

| | |
|---|---|
| **Purpose** | Messages-sent trend chart + per-Instagram-account breakdown |
| **Auth** | Required |
| **Params (query)** | `channel_account_id?: string` — filters to one account; when supplied, `by_channel_account` in the response is always `[]` |

**Success (200)**: `messages_sent` block, `trend` (one point per calendar day in range, zero-filled),
`by_channel_account`.

---

### `GET /engagement`, `GET /automation`, `GET /conversions`

| | |
|---|---|
| **Purpose** | Automation/workflow performance tabs — executions, completions, failures, completion rate, a shallow triggered→sent conversion funnel |
| **Auth** | Required |

**`GET /automation`'s `workflow_completions`/`workflow_failures` are bare numbers, not growth blocks** —
different shape from every other endpoint on this page; see the linked reference before reusing a
generic `MetricBlock` renderer here. **`GET /conversions` has no click-level step** — only
"automation triggered" → "message sent."

---

### `GET /followers`

| | |
|---|---|
| **Purpose** | Follower-count hero tile + growth trend + per-account breakdown |
| **Auth** | Required |

**Growth math is different here**: `growth_pct`/`followers_gained` compare the earliest vs. latest value
*inside* the requested period, not against the previous period the way every other endpoint does.
`current_followers: null` means no data point exists yet (e.g. no Instagram account connected) — render
an empty state, not `0`. Freshness lags further than other metrics: follower counts refresh roughly
every ~24h via instagram-service's own worker, on top of the hourly aggregation cadence.

---

### `GET /content`

| | |
|---|---|
| **Purpose** | Aggregate automation/workflow totals + per-account breakdown |
| **Auth** | Required |

**Aggregate only — no per-post or per-automation ranking.** Do not build a "top performing post/
automation" table against this endpoint; that dimension doesn't exist in this backend yet.

---

### `GET /metric-definitions`

| | |
|---|---|
| **Purpose** | Static dictionary describing every metric this service knows about (name, formula, source, `audience`) |
| **Auth** | Required |

**Returns the full, unfiltered dictionary** — including `mrr`/`dau`/`wau`/`mau`/etc., all tagged
`audience: "admin"`, even though no creator route ever returns a value for them. **Filter client-side on
`audience !== "admin"` before using this to drive any creator-facing label** — the endpoint does not do
this filtering for you.

---

### `POST /events` — client-side product event tracking

| | |
|---|---|
| **Purpose** | Records a batch of client-side (web/mobile) product-usage events — screen views, button taps, onboarding progress, etc. |
| **Auth** | Required |
| **Rate limit** | 120 requests/min **per client IP** (not per user) |
| **Body** | `{ events: ClientEventIn[] }`, max 50 events per request |

`event_name` must be one of exactly nine allowlisted values (`screen_view`, `feature_opened`,
`button_clicked`, `onboarding_started`, `onboarding_completed`, `settings_changed`, `checkout_started`,
`analytics_page_opened`, `filter_used`) — **any unrecognized name in the batch rejects the entire
request with `422`, storing nothing.** `platform` is required: `"web" | "ios" | "android"`.

**Success (200)**: `{ accepted: number, stored: number }`.

**Critical rule — read before wiring this up anywhere**: *nothing* sent here ever appears in any
`GET /analytics/*` response. `messages_sent`, `automation_executions`, and every other KPI come
exclusively from backend domain events (`dm.sent`, `automation.matched`, etc.), never from client
events — see
[Chapter 9 § Product events are NOT business metrics](../frontend-integration/09-analytics-service.md#product-events-are-not-business-metrics--read-this-before-wiring-anything-up).
Don't fire a `button_clicked` expecting it to move a Messages Sent tile; it structurally cannot.

---

### Platform analytics (`/api/v1/platform-analytics/*`) — **do not call from this app**

Real and implemented, but **internal-only**: no location block exists for this prefix in the Nginx
gateway, and the routes have no authentication/authorization dependency of their own in the service —
they rely entirely on not being publicly reachable. This is where DAU/WAU/MAU and all revenue metrics
(MRR/ARR/ARPU, subscriber/churn counts) live; **none of that is available to the creator app through any
route**, and none of it should be — this surface exists for a future, not-yet-built Admin Panel backend
to consume over the internal Docker network only. See
[Chapter 9 § Platform analytics](../frontend-integration/09-analytics-service.md#platform-analytics-admin-only)
for the full reasoning.

---

## USAGE-SERVICE

> **New section.** A full `usage-service` now exists, plus plan-limit enforcement wired into
> instagram-service and automation-service. Full detail, every enforcement call site, and the exact
> non-standard error shape are documented in
> [`docs/frontend-integration/10-usage-service.md`](../frontend-integration/10-usage-service.md); this
> section is the same content at handbook depth. **Read that chapter's error-shape section before
> writing any `error.code === "USAGE_LIMIT_EXCEEDED"` check — that field does not actually exist in the
> response.**

Base path `/api/v1/usage` (no direct host port in local dev — reach it through the Nginx gateway even
when developing locally, unlike every other service). Every route requires
`Authorization: Bearer <access_token>`, scoped to the caller's own data.

**Only 4 of the platform's 9 plan-limit metrics are ever queryable through any API** —
`monthly_messages`, `monthly_dm`, `monthly_comments`, `automation_runs` (all billing-period flow
metrics, reset every UTC calendar month). The other 5 (`accounts`, `automations`, `workflow_steps`,
`message_templates`, `active_workflows` — point-in-time resource counts, never reset) have **no summary
endpoint anywhere**; derive "X of Y used" for those from a list endpoint's array length (`GET /accounts`,
`GET /automation`, `GET /message-templates`) plus `GET /plans/current`'s `limits` object.

### `GET /usage`

| | |
|---|---|
| **Purpose** | All four queryable usage metrics for the caller's current billing period, in one call |
| **Auth** | Required |

**Success (200)**: array of exactly 4 `UsageMetricSummary` objects (see [Chapter 9](09-typescript-models.md)),
always present even for a brand-new user (`used: 0`, never a 404). `limit`/`remaining` are `-1` for an
unlimited plan — render as "Unlimited," never as a literal `-1`.

### `GET /usage/{metric}`

| | |
|---|---|
| **Purpose** | One metric's state |
| **Auth** | Required |
| **Params (path)** | `metric` — one of `monthly_messages`, `monthly_dm`, `monthly_comments`, `automation_runs` |

**Success (200)**: one `UsageMetricSummary` (not an array). **Errors**: `404` for any other metric name
— **including a real resource-metric name like `"automations"`**; it's not queryable via this route at
all, under any path.

### The 403 you'll get elsewhere — not from this router at all

`GET`/`GET /{metric}` above never themselves return a plan-limit `403` — that error comes from the
*other* services' write endpoints when a creator tries to create/send past their limit: `POST
/automation` (`automations`), `POST /message-templates` (`message_templates`), `POST
/automation/{id}/workflow` (`workflow_steps`/`active_workflows` — see
[`WORKFLOW_ENGINE_INTEGRATION.md`](../WORKFLOW_ENGINE_INTEGRATION.md)), and `GET /oauth/callback`'s
redirect (`accounts`, surfaced as `reason=account_limit_reached`, not JSON — see the
`POST /oauth/connect` section above). Three metrics (`monthly_dm`, `monthly_comments`,
`automation_runs`) are enforced **inside async background workers**, never on a live request your app
makes — see the full breakdown in
[the integration reference](../frontend-integration/10-usage-service.md#where-a-limit-is-enforced-but-you-will-never-see-any-live-error-at-all).
For those three specifically, `GET /usage` is the *only* way a creator finds out they're close to or at
their limit — poll it on the dashboard and warn well before `remaining` hits zero.

**The error body itself, when you do get one**:
```json
{ "success": false, "message": "Plan limit reached for automations (3/3)", "data": null,
  "errors": [{ "field": "automations", "message": "limit_exceeded", "limit": 3, "current": 3 }],
  "metadata": null }
```
Detect it with `response.status === 403 && errors[0]?.message === "limit_exceeded"` — **not** by looking
for a `code` field, which this error type never populates (the one exception to
[Chapter 10](10-error-handling.md)'s general "check `error.code` first" rule).

---

## Health checks (all seven services)

`GET /health` (unversioned, no `/api/v1` prefix, no auth) exists on every service including
`payment-service`, `analytics-service`, and `usage-service`. Not typically called by application UI —
useful only for an internal status page. Returns `200` even when `data.status` is `"degraded"` — branch
on `data.status`, not the HTTP status code, if you ever build this. Behind Nginx, each service's health
check is also reachable at a dedicated short path (`/auth/health`, `/instagram/health`,
`/automation/health`, `/webhook/health`, `/payment/health`, `/analytics/health`, `/usage/health`) — see
[Chapter 1 §1.2](01-project-overview.md#12-system-architecture) for the full routing table, and
`/nginx-health` for the gateway's own liveness check (touches no backend at all). `/analytics/health`
and `/usage/health` are generic liveness only — neither is the platform-analytics/internal-usage route,
and neither requires auth, same convention as every other service's health check.

`payment-service` additionally has `GET /api/v1/billing/health` — a deeper operational check (worker
liveness, webhook backlog, Razorpay reachability). It's unauthenticated by design, same as `/health`,
but it's for whoever's on call, not a product screen — see `payment-service/RUNBOOK.md`, not this
chapter, if you need it.
