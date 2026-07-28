# 6. Complete Screen Flow

This chapter walks the entire app screen-by-screen, in the order a real user encounters them. For each
screen: which APIs it calls, what state updates, where it navigates, and how it handles loading/errors/
caching/permissions.

## 6.1 Overall flow map

```mermaid
flowchart TD
    Splash --> HasTokens{"Valid refresh token in secure storage?"}
    HasTokens -- no --> Onboarding --> Login
    HasTokens -- yes --> SilentRefresh["Silent refresh + GET /me"]
    SilentRefresh -- success --> Dashboard
    SilentRefresh -- fail --> Login

    Login -- "no account" --> Register
    Login -- success --> CapabilityCheck
    Register --> Otp --> AddIdentifier -.-> Otp
    Register --> SetPassword --> CapabilityCheck
    Login -- "forgot password" --> ForgotPassword --> ResetPassword --> Login

    CapabilityCheck{"email_verified? phone_verified?\nhas_credential? instagram connected?"}
    CapabilityCheck -- "email not verified" --> VerifyEmail --> CapabilityCheck
    CapabilityCheck -- "phone not verified" --> VerifyPhone --> CapabilityCheck
    CapabilityCheck -- "instagram not connected" --> ConnectInstagram --> InstagramCallback --> CapabilityCheck
    CapabilityCheck -- "all satisfied" --> Dashboard

    Dashboard --> AutomationList --> AutomationCreate
    AutomationList --> AutomationDetail --> AutomationEdit
    Dashboard --> Profile --> Sessions
    Dashboard --> Settings
```

## 6.2 Splash

- **APIs called**: none directly — reads persisted tokens from secure storage.
- **State updates**: hydrate `authStore` from storage; if a refresh token exists, kick off a silent
  refresh (`POST /auth/refresh`) then `GET /auth/me`.
- **Navigation**: → Dashboard (via the capability check, §6.5) if refresh + `/me` both succeed; →
  Onboarding/Login otherwise.
- **Loading**: full-screen splash/logo, no skeleton needed (this should resolve in well under a second
  for a returning user).
- **Errors**: a failed silent refresh here is **not** shown as an error — it's the normal "session
  expired while the app was closed" case; route straight to Login, no toast.
- **Permissions**: none.

## 6.3 Onboarding (marketing/first-run, optional)

- **APIs called**: none.
- **Navigation**: → Login or → Register.
- Purely static/marketing content — no backend dependency.

## 6.4 Register → OTP → (Add Identifier → OTP) → Set Password

Covered in full in [Chapter 4 §4.2](04-authentication-guide.md#42-registration--otp-first-dual-identifier)
and [Chapter 5](05-api-integration-guide.md#registration). Screen-by-screen:

| Screen | Calls | On success | Loading | Errors shown inline |
|---|---|---|---|---|
| `RegisterScreen` | `POST /register/start` | → `OtpScreen` | Button spinner | Duplicate identifier (409), validation (422), rate limit (429) |
| `OtpScreen` | `POST /register/verify-otp`, `POST /register/resend-otp` | → `AddIdentifierScreen` or `SetPasswordScreen`, per `next_step` | Button spinner; resend button disabled during 60s countdown | Wrong/expired code (401), too many attempts (429) |
| `AddIdentifierScreen` | `POST /register/add-identifier` | → `OtpScreen` (loop) | Button spinner | Duplicate (409), validation (422) |
| `SetPasswordScreen` | `POST /register/set-password` | → Dashboard (via capability check) | Button spinner | Weak password (422) |

**Caching**: none of these are cached resources — pure mutations against ephemeral Redis-backed state.
**Permissions**: none required (unauthenticated flow).

## 6.5 Login

- **Calls**: `POST /auth/login`, then `GET /auth/me` on success.
- **State updates**: `authStore.setTokens`; seed `qk.me`.
- **Navigation**: → the **capability check** (a route guard, not a visible screen — see
  [Chapter 14](14-navigation-guide.md)), which redirects further based on `GET /me` +
  `GET /instagram/status`.
- **Loading**: button spinner.
- **Errors**: inline banner for `401`/`429` (see [Chapter 10](10-error-handling.md)).
- **Links off this screen**: "Forgot password?" → `ForgotPasswordScreen`; "Sign in with Google" →
  Google flow → `POST /google/callback`; "Create an account" → `RegisterScreen`.

## 6.6 Forgot Password → Reset Password

- `ForgotPasswordScreen` calls `POST /password/forgot`, always shows the same success message, then
  navigates to `ResetPasswordScreen` (passing the `identifier` along so the user doesn't retype it).
- `ResetPasswordScreen` calls `POST /password/reset` with `{identifier, code, new_password}`. On
  success (no tokens returned) → `LoginScreen` with a "password reset, please log in" toast.

## 6.7 Capability-check gate (not a visible "screen" — a routing guard)

Runs after every login/register success and on app resume. Reads `GET /me` (cached, 5 min staleTime)
and `GET /instagram/status` (fresh, `staleTime: 0`) and routes to the **first** unmet requirement:

1. `email_verified === false` → `VerifyEmailScreen` *(rare in practice — see note below)*
2. `phone_verified === false` → `VerifyPhoneScreen` (the standard destination for a fresh Google
   signup — reuses `phone/change/start` + `phone/change/verify`)
3. no password and no linked Google → `SetPasswordScreen` (reused from registration)
4. Instagram not connected → `ConnectInstagramScreen`
5. Instagram token expired → `ReconnectInstagramScreen` (same screen as #4, different copy)
6. all satisfied → `DashboardScreen`

> **Note**: because the classic OTP-registration path always verifies email as part of registering,
> step 1 is unreachable from that path. It exists purely to handle a theoretical future signup method
> that doesn't pre-verify email — build the screen, but don't expect real users to hit it today.

## 6.8 Connect Instagram / Instagram OAuth Callback

- `ConnectInstagramScreen`: a single "Connect your Instagram account" button calling
  `POST /oauth/connect`, then performing a full redirect (web) or opening a system browser (mobile) to
  the returned `authorization_url`.
- `InstagramCallbackScreen`: the page/deep-link Meta redirects back to. Inspects the five-way branch
  from [Chapter 5](05-api-integration-guide.md#get-oauthcallback) (success / denied / missing params /
  invalid state / no IG account found) — **all HTTP 200**, branch on body content. On success,
  invalidates `qk.instagramStatus`/`qk.instagramAccounts` and returns to the capability-check gate
  (which will now proceed past step 4/5).
- While waiting for the redirect round-trip to land, poll `GET /instagram/status` (see
  [Chapter 5](05-api-integration-guide.md#get-instagramstatus)) so the app notices the connection even
  if the callback page itself is in a different browser context than the main app (common on mobile).

## 6.9 Dashboard

- **Calls**: `GET /me` (cached), `GET /instagram/status` (cached), `GET /automation` (list, for a
  summary count/preview).
- **State**: purely React Query — no dedicated Dashboard store.
- **Navigation**: entry points to Automation List, Profile, Settings.
- **Empty state**: if `GET /automation` returns `[]`, show a "create your first automation" prompt
  instead of an empty list.

## 6.10 Automation List

- **Calls**: `GET /automation`.
- **Loading**: skeleton list rows (see [Chapter 11](11-loading-states.md)).
- **Empty state**: "No automations yet" + create CTA.
- **Row interactions**: tap → `AutomationDetailScreen`; inline enable/disable toggle → optimistic
  `PATCH` (see [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)).
- **Permissions**: capability-gated — this screen should be unreachable without passing the gate (the
  route guard in §6.7 already ensures this), but also handle a `403` defensively (state can change
  mid-session, e.g. Instagram token expiring).

## 6.11 Automation Create

- **Calls**: `useInstagramAccounts()` to populate the account picker, then `POST /automation` on
  submit.
- **Form fields**: Instagram account (required, picker), keyword (required), match type (select,
  default CONTAINS), message template (required, with `{{username}}`/`{{comment}}`/`{{keyword}}`/
  `{{link}}` placeholder helper text and a live preview), link (optional), and an "Advanced" disclosure
  for priority/cooldown/max-triggers/dry-run.
- **Validation**: see [Chapter 12](12-forms.md#automation-form).
- **On success**: navigate to the new automation's detail screen (or back to the list); toast
  `"Automation created"`.
- **On 409 (duplicate keyword)**: inline error on the keyword field, not a toast.

## 6.12 Automation Detail / Edit

- **Calls**: `GET /automation/{id}` (detail), `PATCH /automation/{id}` (edit), `DELETE
  /automation/{id}` (delete, behind a confirm dialog).
- **Optimistic update**: the enable/disable toggle (see [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)).
- **409 handling**: refetch + "this was changed elsewhere" banner (see
  [Chapter 10](10-error-handling.md)).
- **Navigation after delete**: → Automation List.

## 6.13 Profile

- **Calls**: `GET /me`.
- **Actions from here**: → Change Password, → Change Email, → Change Phone, → Google link/unlink, →
  Sessions, → Login History, → Logout.
- There is **no edit-name form** — `name` is not editable via any endpoint (see
  [Chapter 5](05-api-integration-guide.md#get-authme)). If product wants this affordance to exist ahead
  of a backend change, follow the placeholder strategy in [Chapter 18](18-not-implemented.md) — a
  visibly-disabled field with a tooltip, never a silently-broken save button.

## 6.14 Settings

Houses the Change Password / Change Email / Change Phone / Google link-unlink flows described in
[Chapter 4 §4.5–4.6](04-authentication-guide.md) and [Chapter 5](05-api-integration-guide.md). Each is
its own sub-screen with its own start/verify step where applicable.

## 6.15 Sessions & Login History

Covered fully in [Chapter 4 §4.10](04-authentication-guide.md#device-sessions) and
[Chapter 5](05-api-integration-guide.md#get-authsessions). Two distinct screens/tabs, two distinct
shapes — do not merge them into one list component that tries to handle both.

## 6.16 Logout

A confirm dialog → `POST /auth/logout` → clear `authStore` + entire React Query cache → navigate to
Login. See [Chapter 4 §4.9](04-authentication-guide.md#auto-logout-triggers) for the other triggers
that perform this same sequence automatically.
