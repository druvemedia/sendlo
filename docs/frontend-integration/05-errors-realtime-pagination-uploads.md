# Error Handling, Real-Time Features, Pagination, and File Upload

## 7. Error Handling

Every error in every service funnels through the same FastAPI exception handlers
(`sendlo_shared/exceptions/handlers.py`), so the shape is identical everywhere. There are exactly
**three** distinct error shapes, dispatched by exception type.

> **Updated 2026-10-03 — `metadata` on errors is no longer `null`.** Since the Phase 0C observability
> work, every handler fills `metadata.request_id` with the same id as the `X-Request-ID` response header
> (the other `metadata` fields are `null` on errors). Verified live against production the same day:
> ```json
> {"success":false,"message":"Missing bearer token","data":null,
>  "errors":[{"code":"UNAUTHORIZED","message":"Missing bearer token"}],
>  "metadata":{"request_id":"df82da0d-3db6-43a9-b5b9-719ed535a65c","page":null,"page_size":null,"total":null}}
> ```
> The one exception is a truly unhandled `500`, where `metadata` is usually still `null` (the request
> context has already been cleared — see the comment in `handlers.py`). Type `metadata` as
> `ApiResponseMetadata | null` and read `request_id` defensively.

### 7.1 `AppException` subclasses (typed application errors)

```json
{
  "success": false,
  "message": "<human-readable message>",
  "data": null,
  "errors": [{ "code": "<MACHINE_CODE>", "message": "<human-readable message>" }],
  "metadata": { "request_id": "<uuid>", "page": null, "page_size": null, "total": null }
}
```

| Exception | HTTP status | `error_code` | Raised for |
|---|---|---|---|
| `ValidationException` | 422 | `VALIDATION_ERROR` | Business-rule validation failures raised explicitly in service code (as opposed to Pydantic schema errors — see 7.2) — empty/oversized keyword, invalid regex, mismatched registration state |
| `UnauthorizedException` | 401 | `UNAUTHORIZED` | Missing/invalid/expired token, wrong or expired OTP code (`OTP_INVALID` / `OTP_EXPIRED`), revoked/reused refresh token |
| `ForbiddenException` (and its subclass `CapabilityDeniedException`) | 403 | `FORBIDDEN` (base) or one of `EMAIL_NOT_VERIFIED` / `PHONE_NOT_VERIFIED` / `PASSWORD_NOT_SET` / `INSTAGRAM_NOT_CONNECTED` / `INSTAGRAM_RECONNECT_REQUIRED` | Capability gate failures (see [Authentication §9](01-authentication.md#9-the-capability-gate)); also raw Meta webhook signature failures (backend-internal, never seen by frontend) |
| `NotFoundException` | 404 | `NOT_FOUND` | Automation/Instagram account not found or not owned by caller; expired/unknown `registration_id` |
| `ConflictException` | 409 | `CONFLICT` | Duplicate email/phone/keyword; optimistic-concurrency version mismatch on automation update; duplicate Google-linked account |
| `RateLimitException` | 429 | `RATE_LIMITED` | IP rate limits; code limits (`OTP_COOLDOWN`, `OTP_DAILY_LIMIT`, `OTP_ATTEMPTS_EXCEEDED`); automation cooldown/trigger-limit (backend-internal only — never surfaced to frontend, see note below) |
| `ExternalServiceException` | 502 | `EXTERNAL_SERVICE_ERROR` | Google token exchange failed, Meta Graph API call failed, SMTP/MSG91 send failed; also WhatsApp manual-connect credentials rejected by Meta (`WhatsAppCredentialsInvalidError`, a subclass) |
| `UsageLimitExceededException` | 403 | **none in the body** — `errors[0]` is `{field: <metric>, message: "limit_exceeded", limit, current}`; the class's `USAGE_LIMIT_EXCEEDED` code is never serialized | A plan usage limit was hit on a write endpoint. Detect it by `status === 403 && errors[0].message === "limit_exceeded"` (see [Chapter 10](10-usage-service.md#when-a-limit-is-hit--the-exact-error-shape-read-this-before-building-an-upgrade-prompt)) |

> **Note**: `CooldownActive`/`TriggerLimitExceeded` (both subclass `RateLimitException`) are raised
> deep in automation-service's **comment-matching worker**, not from an HTTP route — they're caught
> and logged as a normal "match suppressed" outcome inside the RabbitMQ consumer and never reach any
> HTTP response. The frontend cannot observe these directly; they only affect whether a DM actually
> gets sent for a given comment, invisibly.

**Frontend rule**: branch UI behavior on `errors[0].code` (stable, machine-readable), and show
`message` (or your own localized string keyed by `code`) to the user — never parse `message` text to
make decisions, it is meant for humans and is not a versioned contract.

### 7.2 Pydantic request validation errors (`RequestValidationError`)

Always `422`, but with a **different, richer `errors[]` shape** than 7.1 — no top-level `code`, instead
one entry per invalid field:

```json
{
  "success": false,
  "message": "Validation failed",
  "data": null,
  "errors": [
    { "field": "body.email", "message": "value is not a valid email address", "type": "value_error" },
    { "field": "body.name", "message": "String should have at least 1 character", "type": "string_too_short" }
  ],
  "metadata": { "request_id": "<uuid>", "page": null, "page_size": null, "total": null }
}
```
`field` is a dotted path (`body.email`, `query.hub.mode`, etc.) mirroring FastAPI's `loc` tuple joined
with `.`. **Both this shape and the `AppException` 422 shape share `status 422` and
`message: "..."` — the only reliable discriminator between "this was schema validation" vs "this was a
business rule" is whether `errors[].code` is present (business rule) or `errors[].field`+`errors[].type`
is present (schema).** Build your error-mapping utility to check for `code` first, then fall back to
per-field display using `field`/`message`.

### 7.3 Uncaught/framework errors

```json
{ "success": false, "message": "An unexpected error occurred", "data": null, "errors": [], "metadata": null }
```
Status `500`. No `code`, no field detail — by design (don't leak internals). Show a generic "something
went wrong, please try again" and log `X-Request-ID` from the response headers for support/debugging.

Plain Starlette `HTTPException`s (e.g. a raw 404 from an unmatched route) get:
```json
{ "success": false, "message": "<whatever detail string>", "data": null, "errors": [], "metadata": { "request_id": "<uuid>", "page": null, "page_size": null, "total": null } }
```
at whatever status Starlette assigned — rare in practice since almost every real 4xx in this backend
goes through `AppException`.

### 7.4 UI recommendation per error family

| Family | UI pattern |
|---|---|
| 401 (bad credentials, expired OTP) | Inline field/form error, keep the user on the same screen |
| 401 (expired/revoked/reused token) | Silent refresh attempt, then hard logout + redirect — never show a raw error for this, see [§04 §9–10](04-frontend-architecture.md#9-silent-refresh) |
| 403 (capability) | Redirect/interstitial routing to the specific onboarding step named by `code`, not a dead-end error page |
| 404 | "Not found" empty state — for automation/account detail pages, likely means it was deleted elsewhere; for `registration_id`, restart registration |
| 409 (duplicate identifier/keyword) | Inline field error pointing at the exact field that collided |
| 409 (optimistic concurrency) | Toast/banner: "This was changed elsewhere — refreshing" + auto-refetch, per [§04 §5](04-frontend-architecture.md#5-optimistic-updates) |
| 422 (schema) | Per-field inline errors from `errors[].field`/`message` |
| 422 (business rule, e.g. invalid regex) | Inline error, ideally client-mirrored ahead of submission (regex compile check) so the round trip is rare |
| 429 | Disable the retry action and show a countdown/backoff message; distinguish "resend cooldown" (short, ~60s) from "daily quota"/"brute-force lock" (long — don't show a live countdown for these, just a static "try again later") |
| 502 | "A connected service (Google/Instagram/WhatsApp) is temporarily unavailable" — retry button, since this is usually transient. Exception: a `502` from `POST /whatsapp/accounts/connect` usually means Meta rejected the pasted credentials — show "check your token / phone number id" instead of a plain retry |
| 504 (gateway timeout) | Comes from Nginx, not the service — the request may still have **completed** server-side. Never blindly resubmit a non-idempotent call; re-read the resource first. Most likely on synchronous AI generation (see [Chapter 14](14-gmb.md#synchronous-ai-generation-and-timeouts)) |
| 500 | Generic fallback + support/request-id surface |

---

## 8. File Upload

> **Updated 2026-10-03.** The avatar is no longer the only upload. Four endpoints accept
> `multipart/form-data` with a single field named `file`, and each has a matching `DELETE`:

| Endpoint | Max size (code default) | Formats | Server-side processing | Doc |
|---|---|---|---|---|
| `POST /auth/me/avatar` | 5 MB (`AVATAR_MAX_BYTES`) | JPEG/PNG/WEBP | see [§02](02-api-reference.md#post-meavatar--profile-management-new) | §02 |
| `POST /review/businesses/{business_id}/logo` | 8 MB (`BUSINESS_IMAGE_MAX_BYTES`) | JPEG/PNG/WEBP | Shrunk to fit 1024 px, re-encoded as WEBP; new public URL on every upload | [Chapter 13](13-review-collector.md#business-images-logo-and-welcome-image) |
| `POST /review/businesses/{business_id}/welcome-image` | 8 MB | JPEG/PNG/WEBP | Shrunk to fit 1920 px, re-encoded as WEBP | [Chapter 13](13-review-collector.md#business-images-logo-and-welcome-image) |
| `POST /gmb/locations/{location_id}/logo` | see GMB contract §27.11 | see GMB contract §27.11 | Stored privately (no public URL in any response) | [Chapter 14](14-gmb.md), [GMB contract §27.11](../GMB_FRONTEND_INTEGRATION.md) |

The Review Collector uploads are rate-limited to 20 per hour per user (`BUSINESS_IMAGE_RATE_LIMIT_PER_HOUR`).
Oversized files fail with `422` "Image exceeds the size limit" while streaming, before the whole file is
buffered.

Still **not implemented**: video upload, resumable/chunked upload, upload progress or cancel semantics
beyond a single request, and any general-purpose media endpoint (message attachments, user-chosen
post media). Do not scaffold upload components against assumed endpoint names for anything other than
the four endpoints above.

---

## 9. Real-Time Features

> **Updated 2026-12-23.** Two WebSocket channels exist: the **WhatsApp inbox** stream, and the
> **in-app notification** signal stream (§9.0b), which is switched off by default. Everything else is
> still request/response, so the polling guidance below still applies, and stays the fallback for both.

### 9.0 WhatsApp realtime WebSocket (implemented)

- Mint a ticket: `POST /api/v1/whatsapp/realtime/ticket` (Bearer JWT) → `{ ticket, expires_in: 30 }`.
- Connect: `wss://<host>/api/v1/whatsapp/realtime/stream?ticket=<ticket>`. The ticket is single-use and
  expires after 30 s. A missing, expired or reused ticket closes the socket with code **4401**.
- Frames: `{"event":"message.created"|"message.status_updated"|"conversation.unread_updated","data":{…}}`
  plus `{"event":"heartbeat"}` roughly every 15 s when idle.
- It is a **notification channel only**. After any reconnect, re-fetch via REST; missed events are not
  replayed. Full contract: [Chapter 12 §Realtime](12-whatsapp-service.md#realtime).

### 9.0b In-app notification signals (implemented, off by default)

- Off unless the backend sets `NOTIFICATIONS_REALTIME_ENABLED=true`; while off,
  `POST /api/v1/notifications/realtime/ticket` answers **404** — keep polling the unread count.
- Same ticket flow as WhatsApp: ticket (30 s, single-use) → `wss://<host>/api/v1/notifications/realtime/stream?ticket=<ticket>`.
- Frames: `ready`, `notification.created` (`{id}`), `notification.read` (`{ids}`),
  `notification.read_all` (`{marked_read}`), `heartbeat` (every 25 s when idle). Ids and counts only:
  refetch via REST on every event. Connections end after 3300 s (code **4408**): reconnect with a new ticket.
  Full contract: [Chapter 11 §Real-time signals](11-notification-service.md#real-time-signals-r2-off-by-default).

### 9.1 Polling (everything else)

| What | Poll | Recommended interval | Stop condition |
|---|---|---|---|
| Instagram connection status | `GET /instagram/status` | 3–5s | `connected === true`, or after a bounded timeout (~2 min) with a manual retry fallback — see [§04 §3.3](04-frontend-architecture.md#33-polling-instagramstatus) |
| Automations list (e.g. after triggering a `dry_run` test) | `GET /automation` or `GET /automation/{id}` | On demand (refetch button), not continuous — there is no server signal that a dry-run match happened |
| In-app notification unread count | `GET /api/v1/notifications/unread-count` | On app focus/interval (e.g. 30–60s) | Continuous — there is no push/event telling the frontend a new notification arrived; see [Chapter 11](11-notification-service.md) |
| One WhatsApp outbound send | `GET /api/v1/whatsapp/conversations/{cid}/outbound/{sid}` | Back off: 2s, 4s, 8s… capped ~30s | Status is `SENT`, terminal `FAILED`, or `UNKNOWN` — see [Chapter 12](12-whatsapp-service.md#outbound-status) |
| GMB review sync after `POST /gmb/locations/{id}/sync` | `GET /gmb/locations/{id}/reviews` | On demand / slow interval | The sync is queued, not inline — see [Chapter 14](14-gmb.md) |

### 9.2 Explicitly not implemented (do not build against these)

- **Presence** (who's online) — not implemented; no concept of "online" exists for a creator account.
- **Typing indicators** — not implemented, including in the WhatsApp inbox (the WhatsApp stream carries
  message/status/unread events only). Instagram threads are still never read at all.
- **Live (pushed) notifications feed** — not implemented, but the feed itself now is: **correction — a
  real in-app notification feed exists** (`GET /api/v1/notifications`, unread count, mark-read — see
  [Chapter 11](11-notification-service.md)), it's just not *pushed* to the client — poll
  `unread-count` per the table above. `AuthSecurityEvent` (email/phone change, Google
  link/unlink, mass session revoke, failed login) is a separate, unrelated thing: auth-service still
  sends its own best-effort security **email** directly as a side effect of the mutation, outside this
  notification pipeline entirely — that event has no consumer of its own either way.
- **Live chat** — WhatsApp only: inbound messages arrive over the WebSocket (`message.created`); there
  is no live chat for Instagram.
- **Realtime analytics** — **correction: a creator-facing analytics API now exists**
  (`GET /api/v1/analytics/*`, see [Chapter 9](09-analytics-service.md)), but it is **hourly-aggregated,
  not realtime** — there is no push channel and `period=today` reads back empty until tomorrow's first
  aggregation pass. Don't build a live-updating analytics widget against it; see
  [Chapter 9 § Data freshness](09-analytics-service.md#data-freshness).
- **Event replay / resume cursor** — not implemented on the WhatsApp stream (no `last_event_id`).
  Reconnect with a fresh ticket and exponential backoff, then resynchronise from REST — see
  [Chapter 12 §Realtime](12-whatsapp-service.md#realtime).

---

## 10. Pagination

> **Corrected 2026-10-03.** Earlier revisions said pagination was "not implemented anywhere." Ten
> creator list endpoints paginate. Parameters below were generated from each service's OpenAPI schema;
> ordering was read from the repository query behind each endpoint.

### 10.1 Paginated endpoints

All use 1-based `page` + `page_size` and return the totals in the envelope's `metadata`
(`{ "page", "page_size", "total", "request_id" }`), **except Instagram media**, which uses
`limit`/`offset` and returns `{ items, total }` inside `data`.

| Endpoint | Params (default / max) | Order | Total lives in |
|---|---|---|---|
| `GET /whatsapp/conversations` | `page` (1), `page_size` (20 / 100) | `last_message_at` newest first (nulls last) | `metadata.total` |
| `GET /whatsapp/conversations/{id}/messages` | `page` (1), `page_size` (50 / 100) | `occurred_at` **oldest first** — page 1 is the *oldest* page; the newest messages are on page `ceil(total / page_size)` | `metadata.total` |
| `GET /gmb/locations/{id}/reviews` | `page` (1), `page_size` (20 / 100) | Google update time, newest first | `metadata.total` |
| `GET /gmb/locations/{id}/posts` | `page` (1), `page_size` (20 / 100) | created newest first | `metadata.total` |
| `GET /gmb/locations/{id}/post-series` | `page` (1), `page_size` (20 / 100) | created newest first | `metadata.total` |
| `GET /gmb/post-series/{id}/occurrences` | `page` (1), `page_size` (20 / 100), optional `status` filter | `occurrence_date` newest first | `metadata.total` |
| `GET /notifications` | `page` (1), `page_size` (25 / 100) | created newest first | `metadata.total` |
| `GET /review/reviews` | **required** `business_id`; optional `campaign_id`, `location_id`, `rating` (4–5), `date_from`, `date_to`; `page` (1), `page_size` (25 / 100) | submitted newest first | `metadata.total` |
| `GET /review/feedback` | **required** `business_id`; optional `campaign_id`, `location_id`, `rating` (1–3), `date_from`, `date_to`; `page` (1), `page_size` (25 / 100) | submitted newest first | `metadata.total` |
| `GET /accounts/{account_id}/media` (Instagram) | `limit` (25 / 100), `offset` (0) | `posted_at` newest first (nulls last) | `data.total` |

Out-of-range values (`page` < 1, `page_size` above the max) fail schema validation with `422`. A page
past the end returns an empty `data` array with the real `total`. The total is computed per request, so
it can change between pages while new items arrive. De-duplicate by `id` when merging pages into an
infinite list.

### 10.2 Unpaginated lists

Every other list endpoint still returns its **entire** result set, with `metadata` page fields `null`.
Examples:

- `GET /auth/sessions` — all active sessions for the user
- `GET /auth/login-history` — most recent 50 (a hardcoded server-side `LIMIT`, not client-controlled)
- `GET /accounts` — all Instagram accounts (connected and disconnected) for the user
- `GET /automation` — all automations for the user, server-ordered `priority DESC, created_at ASC`
  (not client-sortable)
- `GET /whatsapp/accounts` — all WhatsApp accounts, **including disconnected ones** (`connected: false`)
- `GET /review/businesses`, `GET /review/businesses/{id}/locations`, `GET /review/locations/{id}/campaigns`
- `GET /gmb/accounts`, `GET /gmb/accounts/{id}/locations`

**Sorting**: no list accepts a sort parameter; sort client-side if you need a different order.
**Filtering**: only the filters listed in §10.1 exist server-side. **Searching**: there is no search
endpoint of any kind (no full-text search, no autocomplete) — filter fetched data client-side.
