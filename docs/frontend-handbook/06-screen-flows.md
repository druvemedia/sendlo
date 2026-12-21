# 6. Complete Screen Flow

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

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
    Login --> LoginCode --> CapabilityCheck
    Register --> PhoneCode --> AddEmail --> EmailCode --> Complete --> CapabilityCheck
    Login -- "lost your number" --> Recover --> CapabilityCheck

    CapabilityCheck{"email_verified? phone_verified?\nhas_credential? instagram connected?"}
    CapabilityCheck -- "email not verified" --> VerifyEmail --> CapabilityCheck
    CapabilityCheck -- "phone not verified" --> VerifyPhone --> CapabilityCheck
    CapabilityCheck -- "instagram not connected" --> ConnectInstagram --> InstagramCallback --> CapabilityCheck
    CapabilityCheck -- "all satisfied" --> Dashboard

    Dashboard --> AutomationList --> AutomationCreate
    AutomationList --> AutomationDetail --> AutomationEdit
    Dashboard --> Profile --> Sessions
    Dashboard --> Settings
    Dashboard --> Analytics["Analytics Dashboard (§6.20)"]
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
- **Navigation**: → Login.
- Purely static/marketing content — no backend dependency.

## 6.4 Register → phone code → email → email code → done

> **Replaced by one entry screen (2026-12-21):** number → code → app, or → onboarding (name, email, email code) for a new
> account. See [Authentication §3](../frontend-integration/01-authentication.md#3-sign-in-or-sign-up-mobile-number--code). Below: older clients.

Flow: [Chapter 4 §4.2](04-authentication-guide.md#42-registration--otp-first-dual-identifier). Contract:
[API reference](../frontend-integration/02-api-reference.md#registration).

| Screen | Calls | On success | Errors shown inline |
|---|---|---|---|
| `RegisterScreen` (name, phone) | `POST /register/start` | → phone code | Malformed phone (422), limits (429) |
| Code screen | `POST /register/verify-otp`, `/register/resend-otp` | → `AddEmailScreen`, or complete, per `next_step` | Wrong/expired code (401), five checks used (429), already has an account (409) |
| `AddEmailScreen` | `POST /register/add-identifier` | → email code | Malformed email (422), limits (429) |
| Completing | `POST /register/complete` | → Dashboard (via capability check) | Registration expired (404): start again |

Buttons show a spinner; the resend button is disabled for 60 s. Nothing here is cached. No permissions required.

## 6.5 Login

- **Calls**: `POST /auth/phone/start`, then `POST /auth/phone/verify`, then `GET /auth/me`. Creates the account for a new number.
- **State updates**: `authStore.setTokens`; seed `qk.me`.
- **Navigation**: phone screen → code screen → the **capability check** (a route guard, not a visible screen — see
  [Chapter 14](14-navigation-guide.md)), which redirects further based on `GET /me` + `GET /instagram/status`.
- **Errors**: inline, see [Chapter 10](10-error-handling.md).
- **Links off this screen**: "Lost access to your number?" → `RecoverScreen`; "Sign in with Google" → Google flow →
  `POST /google/callback`. There is no "Create an account".

## 6.6 Recover the account

Email → code → new mobile number → code → signed in (`POST /recovery/request`, `/verify`, `/phone/request`,
`/phone/verify`). Keep `recovery_token` in memory only. `401 RECOVERY_SESSION_INVALID` → start again from the email.
Always show the same message after the first step.

## 6.7 Capability-check gate (not a visible "screen" — a routing guard)

Runs after every login/register success and on app resume. Reads `GET /me` (cached, 5 min staleTime)
and `GET /instagram/status` (fresh, `staleTime: 0`) and routes to the **first** unmet requirement:

1. `email_verified === false` → `VerifyEmailScreen` *(rare in practice — see note below)*
2. `phone_verified === false` → `VerifyPhoneScreen` (the standard destination for a fresh Google
   signup — reuses `phone/change/start` + `phone/change/verify`)
3. *(no separate step: a verified phone is also a way to sign in)*
4. Instagram not connected → `ConnectInstagramScreen`
5. Instagram token expired → `ReconnectInstagramScreen` (same screen as #4, different copy)
6. all satisfied → `DashboardScreen`

> **Note**: because the classic OTP-registration path always verifies email as part of registering,
> step 1 is unreachable from that path. It exists purely to handle a theoretical future signup method
> that doesn't pre-verify email — build the screen, but don't expect real users to hit it today.

## 6.8 Connect Instagram / Instagram OAuth Callback

- `ConnectInstagramScreen`: a single "Connect your Instagram account" button calling
  `POST /oauth/connect` (passing `platform: "web" | "ios" | "android"` on mobile — see
  [Chapter 15 §15.3](15-mobile-integration.md#153-instagram-oauth-expo)), then performing a full
  redirect (web) or opening a system browser (mobile) to the returned `authorization_url`.
- `InstagramCallbackScreen`: the page/deep-link Meta redirects back to — **correction: `GET
  /oauth/callback` itself always issues an HTTP 302 redirect, it never returns JSON your app reads
  directly.** Your own callback page (`/instagram/callback` on web, the `sendlo://instagram/callback`
  deep link on mobile) is what the backend redirects *to*, carrying a bare `?instagram=connected` or
  `?instagram=failed&reason=...` query string — see
  [Chapter 5](05-api-integration-guide.md#get-oauthcallback) for the full up-to-date `reason` table
  (eight outcomes total: success, denied, oauth_error, invalid_state, account_type_not_supported,
  token_exchange_failed, instagram_already_connected, **account_limit_reached** — the last two are new
  since an earlier revision of this section, which also incorrectly described this endpoint as
  returning JSON with a five-way branch). Read `instagram`/`reason` off your own page's URL, not off any
  response body. On success, invalidate `qk.instagramStatus`/`qk.instagramAccounts` and return to the
  capability-check gate (which will now proceed past step 4/5).
- **`reason=account_limit_reached`**: the caller is already at their plan's `accounts` limit — show an
  upgrade prompt (see [Chapter 10](10-error-handling.md#403-usage-limit-exceeded--the-one-exception-to-101s-check-errorcode-first-rule)),
  not a generic "connection failed" message.
- **Note**: the consent screen itself is now Instagram's own login page — there is no Facebook Page
  picker step in this flow anymore. Remove any onboarding copy/screenshots that reference selecting a
  Facebook Page.
- While waiting for the redirect round-trip to land, poll `GET /instagram/status` (see
  [Chapter 5](05-api-integration-guide.md#get-instagramstatus)) so the app notices the connection even
  if the callback page itself is in a different browser context than the main app (common on mobile).

## 6.9 Dashboard

- **Calls**: `GET /me` (cached), `GET /instagram/status` (cached), `GET /automation` (list, for a
  summary count/preview), `GET /usage` (new — see below).
- **State**: purely React Query — no dedicated Dashboard store.
- **Navigation**: entry points to Automation List, Profile, Settings, **Billing** (§6.17) and
  **Analytics** (§6.20) — both real, implemented sections; neither is a placeholder.
- **Empty state**: if `GET /automation` returns `[]`, show a "create your first automation" prompt
  instead of an empty list.
- **Usage/plan-limit surface — correction, this now exists**: an earlier revision of this handbook said
  "no plan/entitlement check anywhere in automation-service" — that's no longer accurate. Plan-based
  resource/usage limits are real and enforced (see [Chapter 5's USAGE-SERVICE section](05-api-integration-guide.md#usage-service)
  and the [integration reference](../frontend-integration/10-usage-service.md)). This does **not** mean
  a feature is gated behind a paid plan — Free tier can still create automations/connect an account/
  send messages, just at lower caps than a paid plan. Fetch `GET /usage` here and show a compact
  warning (not a blocking banner) when any of the three silently-enforced metrics (`monthly_dm`,
  `monthly_comments`, `automation_runs` — see [Chapter 10](05-api-integration-guide.md#usage-service))
  is above ~90% used, since those three never produce a live error anywhere else in the app — this
  dashboard check is the only place a creator finds out before automations silently stop firing.
- **Subscription status may still be shown, never used to hide/disable anything beyond the real
  plan-limit enforcement above.** A "Pro plan" badge sourced from `GET /subscription` is fine to
  *display*; don't invent an additional client-side feature gate the backend doesn't itself enforce.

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
- **On 403 plan-limit reached** (new — see [Chapter 10](10-error-handling.md#403-usage-limit-exceeded--the-one-exception-to-101s-check-errorcode-first-rule)):
  detect via `errors[0].message === "limit_exceeded"`, **not** `error.code` (this error has none) — show
  the upgrade-prompt pattern from that chapter instead of a generic error toast, and don't confuse it
  with the capability-gate `403` this same screen can also receive.

## 6.12 Automation Detail / Edit

- **Calls**: `GET /automation/{id}` (detail), `PATCH /automation/{id}` (edit), `DELETE
  /automation/{id}` (delete, behind a confirm dialog).
- **Optimistic update**: the enable/disable toggle (see [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)).
- **409 handling**: refetch + "this was changed elsewhere" banner (see
  [Chapter 10](10-error-handling.md)).
- **Navigation after delete**: → Automation List.

## 6.13 Profile

- **Calls**: `GET /me`, `PATCH /me` (name), `POST /me/avatar` (upload/replace picture),
  `DELETE /me/avatar` (remove picture) — see
  [Chapter 5](05-api-integration-guide.md#patch-authme--profile-management).
- **Actions from here**: → Change Email, → Change Phone, → Google link/unlink, →
  Sessions, → Login History, → Logout.
- **Avatar display**: show `avatar_url` if set, else an initials/placeholder avatar (never a broken
  `<img>` for a `null` URL). A creator who signed up with Google gets one automatically; anyone else
  starts with none until they upload one.
- **Editing the name**: an inline-editable field (or an "Edit" affordance opening a small form) calling
  `PATCH /me` — show a saving state and reconcile the cached `User` on success/failure, same pattern as
  any other authenticated mutation in this app.
- **Uploading/changing the picture**: tapping the avatar (or a dedicated "Change photo" button) opens
  the platform's native image picker, then `POST /me/avatar` as `multipart/form-data`. Show upload
  progress/a spinner (this request can take a moment — server-side decode+re-encode), and a clear error
  toast if the backend rejects the file (wrong type, too large, or not a genuinely valid image).
  Provide a "Remove photo" action calling `DELETE /me/avatar`, confirm-gated the same way any other
  destructive-feeling-but-recoverable action in this app is.

## 6.14 Settings

Houses the Change Email / Change Phone / Google link-unlink flows described in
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

## 6.17 Billing — Plans, Checkout, Subscription, Payment & Invoice History

> This section is **real and implemented** (`payment-service`, Razorpay-based) — it is not one of the
> Chapter 18 placeholders. Full endpoint detail in
> [Chapter 5's PAYMENT-SERVICE section](05-api-integration-guide.md#payment-service).

### Plans / Pricing screen
- **Calls**: `GET /plans` — a `PlanCatalog` (`{features, plans}`), not a bare array (Payment Service
  2.0.1). `plans` always includes synthesized Free and Enterprise entries alongside real ones.
- **Content**: one card per plan in `plans` (real, Free, and Enterprise render identically — driven by
  `display`, not special-cased by slug), grouped/filtered client-side by `billing_interval`/`display
  .category` if your layout separates them. Each card's action button uses `display.cta`/`display
  .button_text` — `BUY_NOW`/`START_TRIAL` → start checkout with that plan's `id`; `CONTACT_SALES` →
  a mailto/contact form, no checkout call; `COMING_SOON` → disabled. **Never call `POST /checkout/order`
  for a card whose `id` is `null`** (Free, Enterprise).
- **Comparison matrix**: iterate `features` (the `{key, label, icon}` catalog) × `plans`, looking up each
  plan's actual value from its own (grouped) `features` object per the known key→group mapping in
  [Chapter 9](09-typescript-models.md#typespaymentts) — the catalog list supplies label/icon copy, not
  per-plan values.
- **Loading/empty**: skeleton cards on load; an empty `plans` array is not expected in practice (Free/
  Enterprise are always present) — treat it the same as any other unexpected-empty-response case, not as
  a genuine "nothing to sell yet" state.

### Checkout flow
- **Trigger**: tapping "Subscribe"/"Buy" on a plan card → `POST /checkout/order` with a
  **client-generated `Idempotency-Key`** (disable the button immediately on tap to avoid a second,
  differently-keyed submission). For a recurring plan, offer the `renewal_mode` choice up front if your
  product supports both (`"AUTO"` — auto-debit, default; `"MANUAL"` — pay once, renew yourself later).
- **Both checkout types now stay in-app**, via the same Razorpay Checkout.js widget (web) or
  `react-native-razorpay` (mobile, see [Chapter 15](15-mobile-integration.md)) — this replaced the old
  "subscription checkout redirects to a Razorpay-hosted page and never comes back" flow. Branch only on
  which **mode** to open the widget in:
  - `checkout_type: "order"` (one-time plan, or MANUAL renewal_mode) → open Checkout.js in `order_id`
    mode with the returned `order_id`/`amount`/`currency`.
  - `checkout_type: "subscription"` (AUTO renewal_mode) → open the **same widget** in `subscription_id`
    mode with the returned `provider_subscription_id`. `short_url` is still returned but is a **fallback
    only** (a payment-reminder link, a context with no JS widget) — do not redirect there by default.
- **When the widget's `handler` fires**: immediately call `POST /checkout/verify` with the callback's
  `razorpay_payment_id`/`razorpay_signature` (+ `razorpay_order_id` or `razorpay_subscription_id`,
  matching the mode) — this only confirms the callback's own signature and lets the success page show
  "confirming…" instantly, it does not activate anything by itself.
- **Success/failure page**: route to a screen that **polls** `GET /checkout/session/{id}` (`id` is the
  `payment_id` from an `"order"` response, or the `subscription_id` from a `"subscription"` response)
  until `state` leaves `CREATED`/`PENDING`/`VERIFYING`. Build the UI directly off `state`
  (`PAID`/`FAILED`/`EXPIRED`/`CANCELLED`), not off the widget's own client-side callback — see [Chapter
  5](05-api-integration-guide.md#get-checkoutsessionid) for the full enum and the `retry_allowed` field.
  Cap the poll at a reasonable timeout (e.g. 30–60s) with a "still processing — we'll notify you"
  fallback, since Razorpay's webhook can take a few seconds to arrive and be processed by the outbox
  worker.
- **Errors**: `404 PlanNotFound` (stale plan list — refetch `GET /plans`); `409
  SubscriptionAlreadyExists` (user already has a non-terminal subscription — route to the existing
  Subscription screen instead of retrying checkout); `409 CheckoutInProgress` (a genuinely concurrent
  duplicate — show "checkout already in progress, please wait" rather than resubmitting).

### Subscription management screen
- **Calls**: `GET /subscription` (or `GET /billing/status` for a single-call billing-summary variant —
  see [Chapter 5](05-api-integration-guide.md#get-billingstatus)).
- **404 handling** (on `GET /subscription`): not an error — means "no active subscription," route to the
  Plans screen instead of showing an error state.
- **Cancel**: default action is `POST /subscription/cancel` with `cancel_at_period_end: true` (the
  server-side default too) — label this clearly ("cancels at the end of your current billing period").
  A secondary, confirm-dialog-gated action can call it with `cancel_at_period_end: false` for immediate
  cancellation.
- **Resume**: only show this action when `cancel_at_period_end: true` and `status` is still
  non-terminal — calls `POST /subscription/resume`.
- **`PAST_DUE` state**: check `grace_until` before treating this as "access lost" — while it's still in
  the future, the subscription is fully entitled; show a "renewal issue, grace ends <date>" notice, not a
  hard paywall. For `renewal_mode: "AUTO"` there is still no "update payment method" action to offer
  (doesn't exist — see [Chapter 9 §9.6a](09-typescript-models.md#96a-payment-specific-gaps-and-gotchas));
  for `renewal_mode: "MANUAL"`, show a "Renew now" button instead (see below).
- **Renew now** (MANUAL only): `renewal_mode === "MANUAL"` → `POST /subscription/manual-renew` (no
  body), then the same widget-open + verify + `GET /checkout/session/{id}` flow as any other checkout
  (response is a `checkout_type: "order"` shape).
- **Upgrade/downgrade**: `POST /subscription/change-plan` — offer both `"immediate"` and `"next_cycle"`
  for an upgrade; only offer `"next_cycle"` for a downgrade (don't let the user pick "immediate" for a
  downgrade and then show them the resulting `409`). A `"next_cycle"` response needs no further action
  (just refetch `GET /subscription`, which now shows `pending_plan_id`); an `"immediate"` response
  returns a `checkout` object — treat it exactly like a fresh checkout (open the widget, verify, poll the
  session) since for an AUTO subscription this is a brand-new mandate authorization.

### Payment History screen
- **Calls**: `GET /payments`.
- **Content**: one row per one-time order or subscription billing-cycle charge, each with amount,
  status, method, and timestamp.
- Tapping a row can call `GET /payments/{id}` for detail, though the list response already contains
  every field the detail response does — a detail screen is optional polish, not required to expose new
  data.
- **`FAILED` rows**: show a "Retry payment" action calling `POST /payments/{id}/retry` — but only when
  the payment is actually retryable this way (a one-time order or a MANUAL-renewal charge; an AUTO
  subscription's failed renewal has no self-service retry). The safest way to decide whether to show the
  button is checking `retry_allowed` from `GET /checkout/session/{payment_id}` rather than guessing from
  `Payment.status` alone. A successful retry returns a fresh `checkout` — same widget-open flow as any
  other checkout.

### Invoice History screen
- **Calls**: `GET /invoices`.
- **Content**: a simple list; each row links out to `invoice_url` (Razorpay's own hosted invoice page —
  Sendlo generates no PDF or invoice numbering of its own).

## 6.18 Media Library (instagram-service — new)

- **Calls**: `POST /accounts/{id}/media/sync` (a "Sync latest posts" button), `GET
  /accounts/{id}/media` (the grid), `GET /media/{id}` (detail, optional).
- **This is the one screen in the app with real pagination** — see
  [Chapter 5](05-api-integration-guide.md#get-accountsaccount_idmedia) and
  [Chapter 13 §13.2a](13-react-query-guide.md#132a-real-pagination-get-accountsidmedia). Build genuine
  offset pagination or infinite scroll here; every other list in the app is unpaginated.
- **Content**: a thumbnail grid — `thumbnail_url` (fall back to `media_url` if absent), caption preview,
  like/comment counts, a Reel badge when `media_product_type === "REELS"` (not `media_type`).
- **`thumbnail_url`/`media_url` are temporary, expiring Meta CDN URLs** (unlike `permalink`) — a backend
  worker keeps them fresh automatically (~20h cadence), but the response carries no "last refreshed"
  field. Let your image component's normal HTTP cache handle this screen's session; do **not** persist
  these URLs into `AsyncStorage`/a local DB/offline cache for reuse across app launches — refetch
  `GET /accounts/{id}/media` instead.
- **Loading**: skeleton grid tiles on first load; a spinner on the sync button while
  `useSyncMedia` is pending.
- **Empty state**: "No posts synced yet — tap Sync to pull your latest posts" before the first sync;
  `synced_count: 0` on a later sync is a normal no-op, not an error — don't show a failure toast for it.
- **Permissions**: protected, **not** capability-gated (same as Instagram Accounts — a user with a
  connected account can view/sync media regardless of onboarding-step completion elsewhere).

## 6.19 Message Template Library (automation-service — new)

- **Calls**: `POST/GET/PATCH/DELETE /message-templates*` (full CRUD, per
  [Chapter 5](05-api-integration-guide.md#message-templates--new-standalone-not-capability-gated)).
- **Content**: a list of saved templates (name, type badge, content preview, which
  `{{variables}}` it uses), create/edit form with the same five-token placeholder helper as the
  automation message field (`{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`,
  `{{creator_name}}`).
- **Important**: this library is still **not selectable from the legacy automation-create form** — there
  is no `template_id` field on `Automation` itself. Build it as its own standalone section (e.g. under
  Settings or a "Templates" nav item), not as a picker wired into Automation Create.
- **Now wired into the Workflow Builder**: a `SEND_DM`/`PUBLIC_REPLY` step in the workflow builder (see
  `WORKFLOW_ENGINE_INTEGRATION.md` §10) *can* reference a saved template via `config.template_id`,
  resolved server-side at analyze/publish time — this is a separate mechanism from the legacy
  `Automation.template_id` gap above, scoped only to the newer workflow-step config.
- **Permissions**: protected, **not** capability-gated — reachable before Instagram is connected, unlike
  every `/automation/*` screen.
- **409 handling**: same refetch-and-reapply flow as automation `PATCH` (optimistic-concurrency
  conflict via the `version` column).

## 6.20 Analytics Dashboard (analytics-service — new)

> Full endpoint contract: [Chapter 5](05-api-integration-guide.md#analytics-service) and
> [`docs/frontend-integration/09-analytics-service.md`](../frontend-integration/09-analytics-service.md).
> **Read [Data freshness](../frontend-integration/09-analytics-service.md#data-freshness) before laying
> out this screen** — every number here is at least one hourly aggregation pass old.

- **Calls**: `GET /analytics/overview` (KPI row), `GET /analytics/messaging` (trend + account
  breakdown), `GET /analytics/engagement`, `GET /analytics/automation`, `GET /analytics/followers`,
  `GET /analytics/content`, `GET /analytics/conversions` (tabs/sub-sections), `GET
  /analytics/metric-definitions` (optional — only if building dynamic tooltips/labels).
- **Content**:
  - A period selector driving every call below it: `today | yesterday | last_7_days | last_30_days |
    this_week | last_week | this_month | last_month | custom` (custom needs a date-range picker).
    Re-fetch every visible tab's endpoint on period change — there is no single "give me everything"
    endpoint beyond `overview`'s summary row.
  - **Overview tab**: 6 KPI tiles (messages sent, automation executions, workflow completions/failures,
    followers, media count) each with a growth badge — render `growth_pct: null` as "New" or "—", never
    `0%` — plus a derived workflow-completion-rate tile.
  - **Messaging tab**: a daily trend chart (`trend`, already zero-filled per day — no client-side
    gap-filling needed) and, when more than one Instagram account is connected, an account selector
    (`channel_account_id`) plus a per-account breakdown table/legend.
  - **Engagement / Automation tabs**: trend chart(s) + completion-rate tile. Note `GET /automation`
    returns bare numbers for `workflow_completions`/`workflow_failures` (not growth blocks) — don't reuse
    the same KPI-tile component that expects `{value, previous_period, growth_pct}` here without
    adapting it.
  - **Followers tab**: hero tile (`current_followers`) + growth trend. If `current_followers` is `null`,
    show "Connect an Instagram account to see follower analytics" rather than a `0`.
  - **Content tab**: two summary tiles + account breakdown only — **do not** design this as a
    per-post/per-automation leaderboard; that data doesn't exist.
  - **Conversions tab**: a single two-stage funnel visual (triggered → sent) or one rate tile — not a
    multi-stage funnel implying click-level tracking.
- **Freshness banner**: a persistent, non-dismissible note (e.g. "Analytics update hourly") somewhere on
  this screen. If `period` resolves to including today, either hide today's partial bucket from any
  trend chart or visually mark it "so far / not yet aggregated" rather than showing a plain `0` next to
  real historical days.
- **Loading**: skeleton KPI tiles + skeleton chart on first load per tab; each tab fetches and loads
  independently (don't block the whole screen on the slowest tab).
- **Empty state**: a workspace with zero activity in range gets a normal `200` with zeroed/`null`
  fields, never a `404` — design the empty state around "no automations have run in this period yet,"
  not around catching an error.
- **Permissions**: protected, **not** capability-gated — reachable regardless of Instagram-connection or
  onboarding state (a brand-new workspace just sees all-zero data, which is itself informative).
- **Explicitly out of scope for this screen**: no realtime/live-updating numbers, no DAU/WAU/MAU or
  revenue widgets (platform-only, not available to this app at all — see
  [Chapter 9 § DAU/WAU/MAU](../frontend-integration/09-analytics-service.md#dau--wau--mau) and
  [§ Revenue](../frontend-integration/09-analytics-service.md#revenue)), no top-post/top-automation
  leaderboard.
