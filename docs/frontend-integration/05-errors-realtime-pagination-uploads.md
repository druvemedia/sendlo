# Error Handling, Real-Time Features, Pagination, and File Upload

## 7. Error Handling

Every error in every service funnels through the same three FastAPI exception handlers
(`sendlo_shared/exceptions/handlers.py`), so the shape is identical everywhere. There are exactly
**three** distinct error shapes, dispatched by exception type:

### 7.1 `AppException` subclasses (typed application errors)

```json
{
  "success": false,
  "message": "<human-readable message>",
  "data": null,
  "errors": [{ "code": "<MACHINE_CODE>", "message": "<human-readable message>" }],
  "metadata": null
}
```

| Exception | HTTP status | `error_code` | Raised for |
|---|---|---|---|
| `ValidationException` | 422 | `VALIDATION_ERROR` | Business-rule validation failures raised explicitly in service code (as opposed to Pydantic schema errors — see 7.2) — weak password, empty/oversized keyword, invalid regex, mismatched registration state |
| `UnauthorizedException` | 401 | `UNAUTHORIZED` | Missing/invalid/expired token, wrong password, bad OTP code, revoked/reused refresh token |
| `ForbiddenException` (and its subclass `CapabilityDeniedException`) | 403 | `FORBIDDEN` (base) or one of `EMAIL_NOT_VERIFIED` / `PHONE_NOT_VERIFIED` / `PASSWORD_NOT_SET` / `INSTAGRAM_NOT_CONNECTED` / `INSTAGRAM_RECONNECT_REQUIRED` | Capability gate failures (see [Authentication §9](01-authentication.md#9-the-capability-gate)); also raw Meta webhook signature failures (backend-internal, never seen by frontend) |
| `NotFoundException` | 404 | `NOT_FOUND` | Automation/Instagram account not found or not owned by caller; expired/unknown `registration_id` |
| `ConflictException` | 409 | `CONFLICT` | Duplicate email/phone/keyword; optimistic-concurrency version mismatch on automation update; duplicate Google-linked account |
| `RateLimitException` | 429 | `RATE_LIMITED` | IP rate limits, OTP cooldown/daily-quota, login brute-force lock, automation cooldown/trigger-limit (backend-internal only — never surfaced to frontend, see note below) |
| `ExternalServiceException` | 502 | `EXTERNAL_SERVICE_ERROR` | Google token exchange failed, Meta Graph API call failed, SMTP/MSG91 send failed |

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
    { "field": "body.password", "message": "String should have at least 8 characters", "type": "string_too_short" }
  ],
  "metadata": null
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
{ "success": false, "message": "<whatever detail string>", "data": null, "errors": [], "metadata": null }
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
| 422 (business rule, e.g. weak password/invalid regex) | Inline error, ideally client-mirrored ahead of submission (password policy, regex compile check) so the round trip is rare |
| 429 | Disable the retry action and show a countdown/backoff message; distinguish "resend cooldown" (short, ~60s) from "daily quota"/"brute-force lock" (long — don't show a live countdown for these, just a static "try again later") |
| 502 | "A connected service (Google/Instagram) is temporarily unavailable" — retry button, since this is transient by nature |
| 500 | Generic fallback + support/request-id surface |

---

## 8. File Upload

**One upload endpoint exists: the profile avatar.** `POST /auth/me/avatar` (`multipart/form-data`,
field `file`, JPEG/PNG/WEBP, max 5MB) — see [§02](02-api-reference.md#post-meavatar--profile-management-new).
This is backed by a real MinIO object store (auth-service only), the first and, as of this writing,
only object storage anywhere in this backend. Beyond this one field on `User`, general-purpose media
upload is still **not implemented**:

- Image upload (avatar only) — implemented; anything else — not implemented
- Video upload — not implemented
- Thumbnail upload — not implemented
- Chunked/multipart (resumable) upload — not implemented
- Upload progress/retry/cancel semantics — not implemented beyond a plain single-request upload (no
  resumability to attach richer semantics to)
- Any per-plan upload size/format limit — not implemented for anything other than the avatar's own
  fixed 5MB/JPEG-PNG-WEBP limit (no plan/quota model exists at all — see
  [§00 §3.6](00-overview.md#36-services-requested-in-the-original-brief-that-do-not-exist-in-this-backend))

If/when general media upload is built (post attachments, message media, etc.), the natural shape is
still most likely a new `media-service` with presigned-URL uploads, an outbox-pattern events table
(mirroring `webhook.events`), and a transcoding/thumbnailing worker — the avatar pipeline deliberately
didn't build toward that generality, since a single-field upload didn't warrant it. Do not scaffold
frontend upload components against assumed endpoint names for anything other than the avatar.

---

## 9. Real-Time Features

**No WebSocket server and no Server-Sent Events endpoint exist anywhere in this backend.** Every service
is a stateless HTTP request/response FastAPI app (see each service's `app_factory`-built `main.py`) —
none of them hold open connections to a browser/mobile client. **Correction: push-notification
*registration* now exists and is fully functional** (`notification-service`, see
[Chapter 11](11-notification-service.md)) — but there is no live "is this notification arriving right
now" transport either; the in-app feed and unread count are polled like everything else below, and real
push delivery to a physical device is not yet production-verified regardless (see Chapter 11). All
"real-time-feeling" behavior the frontend can build today is **polling**, and these resources are worth
polling:

| What | Poll | Recommended interval | Stop condition |
|---|---|---|---|
| Instagram connection status | `GET /instagram/status` | 3–5s | `connected === true`, or after a bounded timeout (~2 min) with a manual retry fallback — see [§04 §3.3](04-frontend-architecture.md#33-polling-instagramstatus) |
| Automations list (e.g. after triggering a `dry_run` test) | `GET /automation` or `GET /automation/{id}` | On demand (refetch button), not continuous — there is no server signal that a dry-run match happened |
| In-app notification unread count | `GET /api/v1/notifications/unread-count` | On app focus/interval (e.g. 30–60s) | Continuous — there is no push/event telling the frontend a new notification arrived; see [Chapter 11](11-notification-service.md) |

### 9.1 Explicitly not implemented (do not build against these)

- **Presence** (who's online) — not implemented; no concept of "online" exists for a creator account.
- **Typing indicators** — not implemented; there is no chat/DM-reading feature at all (Sendlo only
  *sends* automated DMs — it never reads a conversation thread).
- **Live (pushed) notifications feed** — not implemented, but the feed itself now is: **correction — a
  real in-app notification feed exists** (`GET /api/v1/notifications`, unread count, mark-read — see
  [Chapter 11](11-notification-service.md)), it's just not *pushed* to the client — poll
  `unread-count` per the table above. `AuthSecurityEvent` (password/email/phone change, Google
  link/unlink, mass session revoke, failed login) is a separate, unrelated thing: auth-service still
  sends its own best-effort security **email** directly as a side effect of the mutation, outside this
  notification pipeline entirely — that event has no consumer of its own either way.
- **Live chat** — not implemented.
- **Realtime analytics** — **correction: a creator-facing analytics API now exists**
  (`GET /api/v1/analytics/*`, see [Chapter 9](09-analytics-service.md)), but it is **hourly-aggregated,
  not realtime** — there is no push channel and `period=today` reads back empty until tomorrow's first
  aggregation pass. Don't build a live-updating analytics widget against it; see
  [Chapter 9 § Data freshness](09-analytics-service.md#data-freshness).
- **Reconnect strategy** — not applicable; there is no persistent connection to reconnect. If a future
  WebSocket/SSE channel is added, standard exponential-backoff reconnect with a `last_event_id`/cursor
  resume would be the natural design given this backend's existing `event_id`-based idempotency
  pattern (`sendlo_shared.event_bus`), but build that when the channel exists, not speculatively.

---

## 10. Pagination

**Not implemented anywhere in this backend.** Confirmed across all four services — not one endpoint
accepts a `page`/`limit`/`cursor`/`offset` query parameter, and not one response populates
`metadata.page`/`page_size`/`total` (the envelope has the fields reserved, but every endpoint sets
`metadata: null`). Concretely, every one of these returns its **entire** result set in a single
response, always:

- `GET /auth/sessions` — all active sessions for the user
- `GET /auth/login-history` — most recent 50 (a hardcoded server-side `LIMIT`, not client-controlled —
  there is no way to request page 2 of login history)
- `GET /accounts` — all Instagram accounts (connected and disconnected) for the user
- `GET /automation` — all automations for the user, server-ordered `priority DESC, created_at ASC`
  (not client-sortable)

**Cursor pagination**: not implemented. **Offset pagination**: not implemented. **Infinite scroll**:
not applicable — render the full array from `useQuery`, no `useInfiniteQuery` needed. **Sorting**: not
implemented for any list — the one fixed server order on `/automation` cannot be overridden by a query
param; if you want a different sort order in the UI, sort the already-fetched array client-side.
**Filtering**: not implemented server-side for any list endpoint — filter/search the fetched array
client-side (acceptable at today's expected list sizes — a creator's own automations/sessions/accounts
— but will need a real backend filter/paginate contract if automation lists grow into the hundreds per
account).

**Searching**: there is no search endpoint of any kind in this backend (no full-text search, no
autocomplete). If your UI needs to "search automations by keyword," filter the array already fetched
from `GET /automation` client-side.
