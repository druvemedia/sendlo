# 10. Error Handling

## 10.1 The three error shapes

Every error, from every service, is one of exactly three shapes (see
[Chapter 8 §8.2](08-api-layer.md#82-serviceserrorts--one-typed-error-class-for-the-whole-app) for the
`ApiError` class that normalizes all three).

> **Updated 2026-10-03: `metadata` on errors carries the request id.** Since the Phase 0C observability
> change to `sendlo_shared/exceptions/handlers.py`, error envelopes set `metadata.request_id` to the same
> value as the `X-Request-ID` response header. The pagination fields are `null` on errors. Captured from
> production (`GET /api/v1/auth/me` without a token, 2026-10-03):
> ```json
> {"success":false,"message":"Missing bearer token","data":null,
>  "errors":[{"code":"UNAUTHORIZED","message":"Missing bearer token"}],
>  "metadata":{"request_id":"df82da0d-3db6-43a9-b5b9-719ed535a65c","page":null,"page_size":null,"total":null}}
> ```
> Exception: on a genuinely unhandled `500`, `metadata` is usually still `null` (the request context
> is already gone by then), and that response may lack the `X-Request-ID` header too. Read
> `metadata?.request_id ?? headers["x-request-id"]` and tolerate both being absent. The examples below
> show the current shape.

**A. Typed application error** (`errors[0].code` present):
```json
{ "success": false, "message": "Please verify your phone number.", "data": null,
  "errors": [{ "code": "PHONE_NOT_VERIFIED", "message": "Please verify your phone number." }],
  "metadata": { "request_id": "7e3c1a2f-…", "page": null, "page_size": null, "total": null } }
```

**B. Request validation error** (`errors[].field` + `errors[].type` present, no `code`):
```json
{ "success": false, "message": "Validation failed", "data": null,
  "errors": [{ "field": "body.name", "message": "String should have at least 1 character", "type": "string_too_short" }],
  "metadata": { "request_id": "7e3c1a2f-…", "page": null, "page_size": null, "total": null } }
```

**C. Unhandled/framework error** (empty `errors[]`):
```json
{ "success": false, "message": "An unexpected error occurred", "data": null, "errors": [], "metadata": null }
```
(`metadata` is usually `null` here; see the note above.)
```json
```

**Rule**: check `error.code` (shape A) first; if absent, fall back to per-field `errors[].field`/
`message` (shape B); if `errors` is empty, show the generic fallback (shape C).

> **One documented exception**: a plan-usage-limit `403` (see [§10.2 below](#403-usage-limit-exceeded--the-one-exception-to-101s-check-errorcode-first-rule))
> has a non-empty `errors[]` with no `code` field at all — it doesn't cleanly match shape A or B. Check
> for it explicitly (`errors[0].message === "limit_exceeded"`) before falling through to the generic
> shape-B/C handling.

## 10.2 Status-by-status catalog and required frontend behavior

### 401 Unauthorized

| Source | Meaning | Frontend behavior |
|---|---|---|
| Login / OTP verify | Wrong credential/code | Inline form error, stay on screen |
| Any business endpoint | Access token expired | **Invisible to the user** — silent refresh + retry (see [Chapter 4 §4.8](04-authentication-guide.md#48-session-expiry--silent-refresh)) |
| `/refresh` itself | Expired, revoked, or reuse-detected refresh token | Hard logout, no message needed beyond redirecting to login (optionally: `"Your session has expired, please log in again"`) |

**UI example** (login failure):
```
┌─────────────────────────────────────────┐
│  ⚠ Invalid credentials                   │
│  That code isn't right. Try again.       │
└─────────────────────────────────────────┘
```

### 403 Forbidden (capability gate)

Never show a raw "Forbidden" message — always route by `code` (see
[Chapter 4 §4.11](04-authentication-guide.md#capability-gates)):

```ts
function handleCapabilityError(error: ApiError, navigate: NavigateFn) {
  switch (error.code) {
    case "EMAIL_NOT_VERIFIED": return navigate("VerifyEmail");
    case "PHONE_NOT_VERIFIED": return navigate("VerifyPhone");
    case "PASSWORD_NOT_SET": return navigate("VerifyPhone"); // old name: no way to sign in
    case "INSTAGRAM_NOT_CONNECTED": return navigate("ConnectInstagram");
    case "INSTAGRAM_RECONNECT_REQUIRED": return navigate("ReconnectInstagram");
    default: return navigate("GenericErrorScreen");
  }
}
```

**UI example** (interstitial, not a toast):
```
┌─────────────────────────────────────────┐
│         📱  Connect Instagram            │
│                                           │
│  You need to connect your Instagram      │
│  account before creating automations.    │
│                                           │
│         [ Connect Instagram ]            │
└─────────────────────────────────────────┘
```

### 403 Usage Limit Exceeded — the one exception to §10.1's "check `error.code` first" rule

> **New.** A plan-usage/resource limit (see [`docs/frontend-integration/10-usage-service.md`](../frontend-integration/10-usage-service.md))
> raises `UsageLimitExceededException` — `403`, but with a body shape that **breaks the "three error
> shapes" rule at the top of this chapter**: it always supplies its own non-empty `errors` array, so the
> shared exception handler's usual `errors[0].code` fallback never fires. There is no `code` field
> anywhere in this error's JSON body, even though `USAGE_LIMIT_EXCEEDED` exists as an internal class
> attribute server-side — it is never actually serialized into the response.

**Actual response body**:
```json
{ "success": false, "message": "Plan limit reached for automations (3/3)", "data": null,
  "errors": [{ "field": "automations", "message": "limit_exceeded", "limit": 3, "current": 3 }],
  "metadata": { "request_id": "7e3c1a2f-…", "page": null, "page_size": null, "total": null } }
```

**Detect it like this — not by checking `error.code`**:
```ts
function isUsageLimitError(error: ApiError): boolean {
  return error.status === 403 && error.errors?.[0]?.message === "limit_exceeded";
}
```
`errors[0].field` names the metric that was hit; `errors[0].limit`/`errors[0].current` give you the
exact numbers for an upgrade prompt without a second round trip. Never confuse this with the
capability-gate `403` above — check `isUsageLimitError` **before** falling through to the capability
`code` switch, since both are `403`s but need entirely different UI (an upgrade prompt vs. an onboarding
redirect).

| Source | Metric | Frontend behavior |
|---|---|---|
| `POST /automation` | `automations` | Inline error or a modal: "You've reached your plan's automation limit — upgrade to create more" |
| `POST /message-templates` | `message_templates` | Same pattern |
| `POST /automation/{id}/workflow` (publish) | `workflow_steps` or `active_workflows` | Same pattern, in the workflow builder |
| `GET /oauth/callback` redirect | `accounts` | **Not this JSON shape at all** — surfaced as `?instagram=failed&reason=account_limit_reached` instead; branch on `reason`, not on a response body |

**Never live-catchable**: `monthly_dm`, `monthly_comments`, `automation_runs` are enforced inside async
background workers, not on any request your app makes — you will never see this error for these three
metrics. Poll `GET /usage` proactively and warn before `remaining` hits zero instead; see
[the integration reference](../frontend-integration/10-usage-service.md#where-a-limit-is-enforced-but-you-will-never-see-any-live-error-at-all).

**UI example** (upgrade prompt, not a generic error toast):
```
┌─────────────────────────────────────────┐
│      🚀  Automation limit reached        │
│                                           │
│  You're using 3 of 3 automations on      │
│  your current plan.                      │
│                                           │
│         [ Upgrade your plan ]            │
└─────────────────────────────────────────┘
```

### 404 Not Found

| Source | Frontend behavior |
|---|---|
| Automation / Instagram account detail | Empty state: "This automation no longer exists" + back button — likely deleted elsewhere |
| Expired `registration_id` | Restart registration from step 1, with a brief explanatory toast |
| `GET /subscription` — no subscription yet, or only terminal ones | **Not an error state** — route to the Plans/Pricing screen, no toast needed |
| `POST /checkout/order` — `PlanNotFound` (deleted/deactivated plan) | Refetch `GET /plans` and show "This plan is no longer available" |
| `GET/POST /subscription/{cancel,resume}` — `SubscriptionNotFound` | Should be unreachable if the UI only shows cancel/resume when `GET /subscription` succeeded; treat as a bug signal |
| `GET /payments/{id}`, `GET /invoices` detail lookups | Not found or not owned — same "no enumeration" pattern as automation/Instagram account detail |

> **Payment-service 404s all share the generic `errors[0].code === "NOT_FOUND"`** — unlike the
> capability-gate 403s (§below), `PlanNotFound`/`SubscriptionNotFound`/`PaymentNotFound`/
> `InvoiceNotFound` do **not** define their own distinct machine code; they only differ by
> `message` text (`"Plan not found"`, `"Subscription not found"`, etc.). If you need to branch UI
> behavior differently per case (as the table above does), match on the endpoint you called, not on
> `error.code` — the code alone cannot distinguish them.

### 409 Conflict

| Source | Frontend behavior |
|---|---|
| Duplicate email/phone at registration or change | Inline field error: `"An account with this email already exists"` |
| Duplicate automation keyword | Inline error on the keyword field |
| Automation `PATCH` optimistic-concurrency conflict | **Cannot be distinguished from a duplicate-keyword 409 by response shape alone.** Always: roll back any optimistic UI change, refetch the resource, show `"This was changed elsewhere — please review and try again"` |
| Google sign-in, existing unverified account | `"An account with this email already exists but is not yet verified — please verify it first"`, link to that flow, not a retry button |
| `POST /checkout/order` — `SubscriptionAlreadyExists` | The user already has a non-terminal subscription — route to the Subscription screen (`GET /subscription`) instead of retrying checkout; message: `"You already have an active subscription"` |
| `POST /checkout/order` — `CheckoutInProgress` | A genuinely concurrent duplicate request (same plan, overlapping in-flight) — show `"Checkout already in progress"` and disable retry for a few seconds, don't resubmit immediately |
| `POST /subscription/cancel` or `/resume` — `SubscriptionAlreadyTerminal` | `"This subscription has already ended"` — route to the Plans screen for a new subscription, since the existing one can't be revived |

> Same generic-code caveat as 404s above: these payment `409`s also all report
> `errors[0].code === "CONFLICT"` — distinguish them by which endpoint you called and the `message`
> text, not by a dedicated code.

### 422 Unprocessable Entity

Two sub-cases (see §10.1 shapes A vs B):
- **Business-rule 422** (e.g. malformed phone number, invalid regex) — usually one entry in `errors[]` with a
  human-actionable message; show it inline, ideally client-mirrored before submit (see
  [Chapter 12](12-forms.md)).
- **Schema 422** — one entry per invalid field; map `errors[].field` (a dotted path like
  `body.email`) to your form's field-error state.

```ts
function applyFieldErrors(errors: ApiErrorDetail[], setFieldError: (field: string, msg: string) => void) {
  for (const e of errors) {
    if (e.field) {
      const fieldName = e.field.split(".").pop()!; // "body.email" -> "email"
      setFieldError(fieldName, e.message);
    }
  }
}
```

### 429 Too Many Requests

| Source | Window | Frontend behavior |
|---|---|---|
| OTP resend cooldown | 60s | Disable resend button, run a live countdown matching the server window |
| 24-hour code limit (`OTP_DAILY_LIMIT`) | Hours | Static message, **no countdown** (too long to usefully display) — e.g. `"Too many attempts. Please try again later or contact support."` |
| General IP rate limit on an endpoint | 60s | Disable the action briefly; retry is safe after the window |

**UI example** (OTP resend, mid-cooldown):
```
[ Resend code in 0:42 ]   ← disabled, live countdown
```

### 500 Internal Server Error

Generic fallback only — never attempt to parse `message` for detail (there is none by design):
```
┌─────────────────────────────────────────┐
│  Something went wrong.                   │
│  Please try again. If this keeps         │
│  happening, contact support and mention: │
│  Request ID: 7e3c1a2f-...                │
└─────────────────────────────────────────┘
```
Always surface the request id here — `metadata.request_id` from the body when present, else the
`X-Request-ID` response header (see
[Chapter 8 §8.4](08-api-layer.md#84-servicesinterceptorts--the-one-place-every-authenticated-call-goes-through))
— it is the one piece of information that makes a support/debugging conversation tractable.

### 502 External Service Error

Google or Meta's API failed, SMTP/MSG91 delivery failed, or (payment-service) **Razorpay's** order/
subscription-creation call failed. Always transient by nature — show a retry action. For a checkout
502 specifically, it's safe to let the user retry the same "Subscribe"/"Pay" tap — the idempotency
handling described in [Chapter 5](05-api-integration-guide.md#post-checkoutorder) means a retry with
the same `Idempotency-Key` won't double-charge if the first attempt actually did partially succeed
server-side before failing:
```
┌─────────────────────────────────────────┐
│  ⚠ Google is temporarily unavailable      │
│         [ Try again ]                    │
└─────────────────────────────────────────┘
```

Two `502`s need a different message: `POST /whatsapp/accounts/connect` returns `502` when Meta rejects
the pasted credentials ("Check your access token and phone number ID"), and WhatsApp/GMB calls that hit
Meta/Google can fail transiently. See
[integration ch12](../frontend-integration/12-whatsapp-service.md#post-whatsappaccountsconnect).

### 504 Gateway Timeout

A `504` comes from the **proxy**, not from a service. No `error_page` is configured in `infra/nginx/`, so
the body is Nginx's default HTML page (or the TLS front proxy's own page), not the JSON envelope.
Your error normalizer must handle a non-JSON body. It means the proxy stopped waiting (30 s by default
for most routes); **the request may still have completed on the server**. Never auto-retry a
non-idempotent call after a `504`. Re-read the resource first. The known case is synchronous GMB AI
generation (45 s server budget behind a 30 s proxy timeout), covered in
[integration ch14](../frontend-integration/14-gmb.md#synchronous-ai-generation-and-timeouts).

## 10.3 A single error-mapping utility

```ts
// services/errorMessages.ts
import { ApiError } from "./error";

export function getDisplayMessage(error: ApiError): string {
  if (error.code) {
    const map: Record<string, string> = {
      EMAIL_NOT_VERIFIED: "Please verify your email address.",
      PHONE_NOT_VERIFIED: "Please verify your phone number.",
      PASSWORD_NOT_SET: "Please add a verified mobile number or link a Google account.",
      INSTAGRAM_NOT_CONNECTED: "Please connect your Instagram account first.",
      INSTAGRAM_RECONNECT_REQUIRED: "Your Instagram connection has expired. Please reconnect.",
      UNAUTHORIZED: "Invalid credentials.",
      NOT_FOUND: "We couldn't find that.",
      CONFLICT: "This already exists or was changed elsewhere.",
      RATE_LIMITED: "Too many attempts. Please try again later.",
      EXTERNAL_SERVICE_ERROR: "A connected service is temporarily unavailable. Please try again.",
    };
    return map[error.code] ?? error.message;
  }
  if (error.errors.length > 0) return error.errors[0].message; // schema validation
  return "Something went wrong. Please try again.";
}
```

Use this in every toast/banner call site so error copy is centralized and consistent — never inline a
raw `error.message` string directly in a component.

## 10.4 Errors that are backend-internal and NEVER reach the frontend

`CooldownActive` / `TriggerLimitExceeded` (both a form of `RATE_LIMITED`) are raised deep inside
automation-service's comment-matching **worker**, not from any HTTP route — they silently suppress a DM
send and never produce an API response. Do not build UI expecting to see these as errors from any
endpoint call; they only affect whether a DM was sent for a given comment, invisibly to the frontend
(see [Chapter 18](18-not-implemented.md#delivery-historydm-log) — there's no delivery-log endpoint to
observe this outcome at all today).
