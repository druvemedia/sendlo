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
  "is_active": true, "email_verified": true, "phone_verified": true, "google_linked": false,
  "created_at": "2026-01-15T09:00:00Z"
}
```

**Cache strategy**: `staleTime: 5 * 60_000` (5 min) — rarely changes mid-session.

**React Query hook**
```ts
function useMe() {
  return useQuery({ queryKey: qk.me, queryFn: auth.getMe, staleTime: 5 * 60_000 });
}
```

There is **no `PATCH /me`** — editing the display `name` is **not implemented in backend**. Do not
build an "edit profile name" form that calls a nonexistent endpoint; see
[Chapter 18](18-not-implemented.md) for the placeholder strategy if product wants this UI to exist
ahead of the backend.

---

## INSTAGRAM-SERVICE

### `POST /oauth/connect`

| | |
|---|---|
| **Purpose** | Start the Instagram OAuth flow — returns Meta's authorization URL |
| **Auth** | Required |
| **Rate limit** | 10 req / 60s per IP |
| **Body** | none |

**Success (200)**: `{ authorization_url: string }`.

**Frontend behavior**: this is **not** a background fetch-and-done action — you must perform a **full
browser redirect** (web) or open a **system browser / in-app browser** (mobile, e.g.
`expo-web-browser`'s `openAuthSessionAsync`) to `authorization_url`. A background XHR cannot render
Meta's own login/consent screen.

**Loading state**: button spinner between tapping "Connect Instagram" and the redirect firing.

**React Query hook**
```ts
function useConnectInstagram() {
  return useMutation({
    mutationFn: instagram.connect,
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

> ### ⚠️ This endpoint ALWAYS returns HTTP 200 — for every outcome, including failure.
> There is no 4xx/5xx to branch on. **You must inspect the response body's `data`/`message`** to know
> what happened. A generic "non-2xx = error" HTTP client wrapper will silently treat a failed
> connection as a success unless you special-case this one call.

**Five possible outcomes, all HTTP 200:**

| Case | `message` | `data` |
|---|---|---|
| User denied consent / Meta error | `"Instagram connection was not completed"` | `{ error, error_description }` |
| `code`/`state` missing | `"Missing code or state"` | `null` |
| `state` invalid/expired/already used | `"Invalid, expired, or already-used OAuth state"` | `null` |
| No IG business account on any Facebook Page | *(descriptive error text)* | `null` |
| Success | `"Instagram account connected"` | `InstagramAccountResponse` |

**Your app owns the actual redirect page** at whatever URL matches `META_REDIRECT_URI` in the backend's
config — that page calls (or proxies to) this endpoint, inspects the five-way branch above, and then
client-side-navigates accordingly.

**State update on success**: invalidate `qk.instagramStatus`, `qk.instagramAccounts`.

**Example screen**: `InstagramCallbackScreen` — shows a spinner while resolving, then either "Connected!"
with a continue button, or a specific failure message with a "try again" button back to
`useConnectInstagram`.

---

### `GET /accounts`

| | |
|---|---|
| **Purpose** | List the user's Instagram accounts, connected and disconnected |
| **Auth** | Required |

**Success (200)**: `InstagramAccount[]` (unpaginated).

**Cache strategy**: `staleTime: 30_000`.

**React Query hook**
```ts
function useInstagramAccounts() {
  return useQuery({ queryKey: qk.instagramAccounts, queryFn: instagram.listAccounts, staleTime: 30_000 });
}
```

**Example screen**: `InstagramAccountsScreen` — filter client-side on `connected` to separate active
from historical rows; each active row has a "Disconnect" action.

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

> Every endpoint below requires **both** a valid access token **and** passing the capability gate (see
> [Chapter 4 §4.11](04-authentication-guide.md#capability-gates)). A `403` here is almost always a
> capability failure, not an ownership issue — check `errors[0].code` first.

### `POST /automation`

| | |
|---|---|
| **Purpose** | Create a keyword → DM automation rule |
| **Auth + capability** | Required |
| **Body** | see below |

```ts
interface AutomationCreateInput {
  instagram_account_id: string;               // UUID — from GET /accounts, must be the user's own
  keyword: string;                             // 1-100 chars
  match_type?: "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX"; // default CONTAINS
  message_template: string;                    // 1-4000 chars, supports {{username}} {{comment}} {{keyword}} {{link}}
  link?: string | null;                        // ≤2048 chars
  priority?: number;                            // default 0
  cooldown_seconds?: number;                    // default 0, ≥0
  max_triggers_per_user?: number | null;        // default null (unlimited), ≥1 if set
  dry_run?: boolean;                            // default false
}
```

**Success (201)**: `Automation`.

**Errors**: `422` empty/oversized keyword, or invalid REGEX pattern (message includes the Python regex
compiler's error text — display it verbatim, it's specific and actionable); `409` an **active**
automation on this account already has this exact keyword (after case/diacritic-insensitive
normalization — `"Link"` and `" link "` collide).

**Frontend validation**: keyword 1–100 chars; message template 1–4000 chars; if `match_type ===
"REGEX"`, attempt a client-side `new RegExp(pattern)` compile check before submit to catch obviously
broken patterns early (the backend is the authority, but this saves a round trip).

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

**Success (200)**: `Automation[]` — **unpaginated**, server-ordered `priority DESC, created_at ASC`
(not client-sortable via any param — re-sort the fetched array client-side if you want a different
order in the UI).

**Cache strategy**: `staleTime: 30_000`.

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

## Health checks (all three services)

`GET /health` (unversioned, no `/api/v1` prefix, no auth) exists on every service. Not typically called
by application UI — useful only for an internal status page. Returns `200` even when `data.status` is
`"degraded"` — branch on `data.status`, not the HTTP status code, if you ever build this.
