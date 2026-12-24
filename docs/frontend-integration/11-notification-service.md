# 11. Notification Service

> **New chapter.** A full `notification-service` now exists in this repository — it did not exist when
> [Chapter 18 §18.4 of the companion handbook](../frontend-handbook/18-not-implemented.md#184-notifications)
> was written, and that section is now **stale/incorrect**: there is a real `notification_deliveries`
> table, a real in-app notification feed, a real device-token registry, and real per-user preferences.
> Every claim below is traceable to `notification-service/app/**`. Built across 9 internal implementation
> gates plus a final production-readiness review (see `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md`
> for the full audit trail) — treat this chapter, not Chapter 18 §18.4, as current.

## What this is, in one paragraph

`notification-service` is the platform's single notification pipeline: every event that matters to a
creator (a workflow step failing, a subscription about to expire, an Instagram token about to expire, a
usage threshold reached, plus Super Admin manual campaigns) fans out through one or more of three
channels — **EMAIL**, **IN_APP**, **PUSH** — governed by a per-user opt-in/opt-out preference model. This
chapter covers the four **creator-facing** endpoint groups: notification preferences, device-token
registration (for push), and the in-app notification feed itself (list/unread-count/mark-read). It does
**not** cover the Super Admin notification control plane (template authoring, campaigns, delivery
analytics) — that's a separate, admin-only surface documented in the companion
[admin-frontend-integration handbook, Chapter 6](../admin-frontend-integration/06-notifications.md).

## Base path and auth

`/api/v1/notifications` on `notification-service`, reached through the Nginx gateway (no direct host port
mapping in local dev, same as usage-service and analytics-service's client-tracking endpoint). Every route
requires `Authorization: Bearer <access_token>` and resolves the caller's identity **from the JWT only** —
there is no `user_id` path or query parameter anywhere in this API, and every underlying repository query
is scoped by that JWT-derived id at the query level, not just checked in the route handler
(`notification-service/app/repositories/in_app_notification_repository.py`'s own docstring:
*"one user can never reach another user's notification by guessing/enumerating ids"*). There is no
`/api/v1/internal/*` public route on this service either (admin-service-credential-gated, docker-network
only) — never call it from a creator app.

`PATCH /notifications/preferences` and `POST /notifications/device-tokens` answer **403** `ACCOUNT_RESTRICTED`
while the account is being deleted (**503** `TEMPORARILY_UNAVAILABLE` while that can't be confirmed). Reads,
mark-read and device-token deletion keep working (H1, 2026-11-24;
[Chapter 15 §15.7](15-account-deletion.md#157-restricted-accounts-on-other-services-routes-h1-2026-11-24)).

## Endpoints

### `GET /notifications` — list the in-app feed

| | |
|---|---|
| **Purpose** | Paginated in-app notification list, newest first |
| **Auth** | Required |
| **Params (query)** | `page` (default 1), `page_size` (default 25, max 100); optional `category` (repeatable: `activity`, `billing`, `security`, `account`; any listed group matches) and `unread_only` (default `false`). Any other `category` value is a 422. |

`metadata.total` counts what matches all the filters given. Order: `created_at` newest first, then `id`, so
notifications created in the same instant keep one fixed order and never move between pages. Example:
`GET /notifications?category=activity&category=billing&unread_only=true&page=1&page_size=25`.

**Success (200)**:
```json
{
  "success": true, "message": "Success",
  "data": [
    {
      "id": "b0a759ca-c677-417b-9989-cabc8d250f25",
      "notification_key": "workflow_failed",
      "title": "Workflow step failed",
      "body": "Your automation's send_dm step failed after 3 attempts.",
      "icon_url": null,
      "action_url": null,
      "is_read": false,
      "read_at": null,
      "created_at": "2026-08-19T10:47:28.559169Z",
      "category": "activity"
    }
  ],
  "errors": [], "metadata": { "page": 1, "page_size": 25, "total": 12 }
}
```
An account with zero notifications returns an empty array, never a 404 — same "always-populated,
never-missing" convention as usage-service's `GET /usage`.

**Categories (2026-12-23).** `category` is the website group of the notification's in-app template category,
set on every item of the list, the detail and the mark-read response:

| `category` | Template categories | Today, for example |
|---|---|---|
| `activity` | PRODUCT, AUTOMATION | reviews, Google Business posts and replies, automation failures; also the Instagram token and usage-limit reminders and manual campaign sends (their templates are PRODUCT) |
| `billing` | BILLING | payments, subscriptions, trial |
| `security` | SECURITY, AUTHENTICATION | account security alerts |
| `account` | SYSTEM, ONBOARDING | Instagram and Google connections |
| `null` | (no in-app template any more) | listed without a filter only; matches no `category` filter |

Render an unknown or `null` value as a plain notification: the list without filters is always complete.

### `GET /notifications/{notification_id}` — single-notification detail

Same response shape as one list item. **404** if the id doesn't exist *or* belongs to another user —
these two cases are indistinguishable by design (a `403`/different error would leak "this id exists but
isn't yours," which the ownership-isolation guarantee above deliberately avoids). Live-verified this
session: an attacker JWT probing a real victim's notification id gets a plain `404 Notification not
found`, not a 403 and not the victim's data.

### `GET /notifications/unread-count`

| | |
|---|---|
| **Success (200) `data`** | `{ "unread_count": 3, "by_category": { "activity": 2, "billing": 1, "security": 0, "account": 0 } }` |

`by_category` (added 2026-12-23) always has all four groups. Notifications without a category count in
`unread_count` only, so the four can add up to less than it.

Cheap, dedicated count query — don't derive this by paginating the full list and counting client-side.
Good candidate for a badge you poll on app focus/interval. Polling stays the baseline: the optional
real-time signal below ([Real-time signals](#real-time-signals-r2-off-by-default)) only tells an open
tab when to refetch, and is switched off by default.

### `POST /notifications/{notification_id}/read` — mark one read

Idempotent — marking an already-read notification read again just returns the same row unchanged
(`is_read: true`, `read_at` unchanged from the first mark). 404 under the same ownership rule as detail.

### `POST /notifications/read-all` — mark every unread notification read

| | |
|---|---|
| **Success (200) `data`** | `{ "marked_read": 7 }` — the count actually changed, `0` if nothing was unread (a safe no-op, not an error) |

A single bulk `UPDATE`, not a fetch-then-loop — cheap regardless of how many notifications exist.

### Real-time signals (R2, off by default)

Added 2026-12-23. **Switched off** unless the backend sets `NOTIFICATIONS_REALTIME_ENABLED=true`; while
off, the ticket route answers `404` and the stream refuses every connection, so a client must treat
"no real-time" as normal and keep polling. Even when on, the socket is a **"something changed, refetch"
signal only**: events carry ids and counts, never a title, body or link, and nothing is replayed. The REST
endpoints above stay the source of truth; a client that misses events loses nothing it cannot refetch.
Same flow as the WhatsApp stream ([Chapter 12 §Realtime](12-whatsapp-service.md#realtime)).

**1. Get a ticket** — `POST /api/v1/notifications/realtime/ticket` (Bearer JWT, no body).

| | |
|---|---|
| **Success (200) `data`** | `{ "ticket": "<opaque>", "expires_in": 30, "stream_path": "/api/v1/notifications/realtime/stream", "heartbeat_seconds": 25 }` |
| **404** | Real-time is switched off. Poll; try again much later (e.g. next page load). |
| **401** | No/invalid JWT (refresh it as for any route). |
| **429** | More than 20 tickets a minute for this user. Back off. |
| **503** `REALTIME_UNAVAILABLE` | The backend cannot reach Redis. Poll; retry with backoff. |

The ticket is single-use, valid for `expires_in` seconds, and only opens a socket for the same user. Never
reuse one; get a new ticket for every connection attempt.

**2. Connect** — `wss://<host>/api/v1/notifications/realtime/stream?ticket=<ticket>`. The client sends
nothing (small keep-alive frames are ignored; anything over 256 characters closes the socket with `1009`).

**3. Events** (JSON text frames `{ "event": ..., "data": {...} }`):

| `event` | `data` | What to do |
|---|---|---|
| `ready` | `{ "heartbeat_seconds": 25, "max_connection_seconds": 3300 }` | Sent once on connect. Refetch the unread count and any open list (you may have missed changes while connecting). |
| `notification.created` | `{ "id": "<uuid>" }` | A new notification exists. Refetch the unread count and open lists. |
| `notification.read` | `{ "ids": ["<uuid>", ...] }` | Marked read elsewhere (another tab or device). Update or refetch. |
| `notification.read_all` | `{ "marked_read": 7 }` | Mark-all-read elsewhere (also sent instead of a very long `ids` list). Refetch. |
| `heartbeat` | `{}` | Nothing happened for `heartbeat_seconds`. If nothing at all arrives for about two heartbeats, treat the socket as dead and reconnect. |

**4. Close codes** after the socket was accepted: `4408` — the connection reached
`max_connection_seconds`; get a new ticket and reconnect at once. `1011` — the server lost Redis;
reconnect with backoff and keep polling. A refused handshake (switched off, bad/used/expired ticket,
more than 5 sockets for this user on one server, Redis down) shows in browsers as a failed connection
(`1006`): poll, and retry later with a new ticket and exponential backoff.

Events are published only after the change is committed, so a refetch triggered by one always sees it.
The website does not use this channel yet (planned as W2, behind its own switch).

### `GET /notifications/preferences`

| | |
|---|---|
| **Success (200) `data`** | `{ "marketing_opt_in": false, "optional_channels": { "email": true, "push": true, "in_app": true } }` |

**A brand-new user who has never touched this endpoint still gets this exact default shape**, not a 404
— the row is materialized on first read if it doesn't exist yet (`get_or_create_for_user`). Build your
settings screen assuming this response always exists; there is no "no preferences set yet" empty state to
handle.

### `PATCH /notifications/preferences`

| | |
|---|---|
| **Body** | `{ "marketing_opt_in"?: boolean, "optional_channels"?: { [key: string]: boolean } }` — both fields optional, send only what changed |

`optional_channels` is a **merge, not a replace** — `PATCH { optional_channels: { email: false } }`
leaves `push`/`in_app`/`sms` exactly as they were, never resets them to defaults. Valid keys are exactly
`email`, `push`, `in_app`, `sms` (case-sensitive, lowercase) — an unknown key returns a `422`.

**What each field actually controls, read before building the settings screen**:

| Preference tier | Controlled by | Notes |
|---|---|---|
| **MANDATORY** | Nothing — always delivered | Security/critical notifications bypass every preference check unconditionally, before any table lookup even happens. There is no toggle anywhere that can suppress a MANDATORY-tier notification. Don't build a UI control implying one exists. The in-app `workflow_failed` alert is one of these since migration `b8d3f7a1c5e2` (2026-12-25); its email and push stay OPTIONAL. |
| **OPTIONAL** (per-channel) | `optional_channels.<key>` | Defaults to `true` for all three (`email`/`push`/`in_app`) — opt-out, not opt-in. `sms` exists in the key set for future use; there is no SMS channel wired to any rule today (see the companion admin chapter's channel list). |
| **MARKETING** | `marketing_opt_in` | Defaults to `false` — **opt-in required**, a deliberate product decision (confirmed 2026-08-19), distinct from the OPTIONAL tier's opt-out default. A marketing-tier campaign to a user who never opted in is silently suppressed (`SUPPRESSED` delivery status on the backend, never sent, never an error either side). |

### `POST /notifications/device-tokens` — register a push device

| | |
|---|---|
| **Body** | `{ "platform": "IOS" \| "ANDROID" \| "WEB", "device_id": string, "credential": { ... }, "apns_environment"?: "sandbox" \| "production", "app_version"?: string }` |
| **Rate limit** | 10 registrations per minute per user (`NOTIFICATION_DEVICE_REGISTER_RATE_LIMIT_PER_MINUTE`) → `429` |

`credential`'s shape depends on `platform` — this is the exact payload each native/web SDK gives you,
passed through opaquely:

```ts
type DeviceCredential =
  | { device_token: string }                                    // IOS (APNs device token)
  | { registration_token: string }                               // ANDROID (FCM registration token)
  | { endpoint: string; keys: { p256dh: string; auth: string } }; // WEB (PushSubscription.toJSON() shape)
```

> **Native tokens only (added 2026-10-12).** iOS delivery goes **directly to APNs** and Android to FCM
> HTTP v1 (`app/providers/apns.py`, `fcm_android.py`); there is no Expo-push or FCM-for-iOS path. Send the
> raw APNs token for `IOS` and the FCM registration token for `ANDROID`. In Expo that is
> `getDevicePushTokenAsync()`, **not** `getExpoPushTokenAsync()`.
> See [handbook ch15 §15.9](../frontend-handbook/15-mobile-integration.md#159-push-notifications-which-token-to-register).

> **Validation (Unified Notifications Phase 0, 2026-12-22).** The request is now checked strictly and
> answers `422` (the message never echoes the token) when:
> - `device_id` is not 1–255 characters of `A–Z a–z 0–9 . _ : -`;
> - IOS `device_token` is not 64–200 hex characters (an Expo push token is rejected);
> - ANDROID `registration_token` is not 20–4096 characters of `A–Z a–z 0–9 _ : - .`;
> - WEB `endpoint` is not `https` on a browser push service (FCM, Mozilla, Windows, Apple), or `keys` is missing;
> - `credential` has any other key, or `apns_environment` is sent for a non-IOS platform.
>
> Send `apns_environment` on iOS, read at runtime from the `aps-environment` of the provisioning
> profile the app was signed with (never from the build profile's name):
> - EAS `development` (the development client: internal distribution, signed ad hoc) → `"production"`;
> - EAS `preview` (internal distribution, signed ad hoc) → `"production"`;
> - TestFlight and App Store → `"production"`;
> - a local Xcode / `expo run:ios` debug build signed with a development profile → `"sandbox"`.
>
> EAS signs internal-distribution device builds ad hoc, so the development client registers
> `"production"` (corrected 2026-12-24). The server picks the APNs host per device from the
> registered value. Without it the server's `APNS_USE_SANDBOX` decides, and a mismatch invalidates
> the token at the first send.
>
> One physical token belongs to one account: registering a token that another account (or another
> `device_id`) holds switches the older registration off. A user keeps at most 10 devices; the least
> recently seen is removed first. When every session of a user is revoked (`SESSIONS_REVOKED`, phone
> change), all their devices are switched off; register again on the next launch.

> **Session check (M-A Phase 1, 2026-12-24; off until `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` is
> turned on).** Registration is then accepted only while the sign-in session behind the access token is
> still active. Nothing is stored when it answers:
> - **401** `SESSION_INACTIVE`: the session has ended (logout, sign out everywhere, a phone change made on
>   another device, recovery, refresh-token reuse). Handle it like any `401`: refresh; the refresh of an
>   ended session fails, so sign out. Don't retry the registration with the same access token.
> - **503** `TEMPORARILY_UNAVAILABLE`: the server could not confirm the session. Retry at the next launch
>   or foreground.
>
> `GET` and `DELETE /notifications/device-tokens` never depend on this check, so the sign-out clean-up
> keeps working.

Re-registering the same `(your JWT's user, device_id)` **upserts in place** — call this again whenever a
token rotates (APNs/FCM tokens do rotate) rather than trying to delete-then-recreate; the server also
auto-revalidates a previously-invalidated token on re-registration (see "why a token stops working"
below). **Success (200) never echoes `credential` back** — there is no legitimate reason for a client to
re-read the secret it just submitted:

```json
{
  "success": true, "message": "Device token registered",
  "data": {
    "id": "d2faedb0-1feb-4e7c-9b61-ce559269ae73",
    "platform": "IOS", "device_id": "iphone-15-abc123",
    "is_valid": true, "apns_environment": "production", "app_version": "1.0.1",
    "last_used_at": null, "last_seen_at": "2026-08-19T07:49:02.993379Z",
    "created_at": "2026-08-19T07:49:02.993379Z"
  }
}
```

### `GET /notifications/device-tokens` — list my devices (Phase 0, 2026-12-22)

Returns the caller's own devices, valid or not, in the same shape as above (never `credential`).
Use it to find your own row by `device_id`, for example to `DELETE` it before logging out.

### `DELETE /notifications/device-tokens/{device_token_id}`

Unregisters one of *your own* devices (e.g. on logout, or a "manage devices" settings screen). 404 if the
id doesn't exist or belongs to another user — same ownership rule as everywhere else in this API.

### Why a device might stop receiving push without any client-side error

A push send that comes back "this token is dead" (APNs `BadDeviceToken`/`Unregistered`, FCM
`UNREGISTERED`/`NOT_FOUND`) flips that device's `is_valid` to `false` **server-side**, silently — there
is no event or webhook telling your app this happened. **Design implication**: if you ever build a
"push enabled" indicator, don't infer it purely from "a token was registered once" — there's no live
endpoint to check `is_valid` from the creator side today (device-token status is currently an
**admin-only** view — see the companion admin chapter's user-visibility section). The practical fix is to
re-register on every app launch/focus (cheap — it's an upsert) rather than relying on a stale local
"already registered" flag.

## Multi-device behavior

A user can register any number of devices across all three platforms simultaneously (there is no limit,
and no "N devices max" enforcement). **Push fans out to every currently-valid device independently** — one
delivery attempt per device, not one attempt per user. A permanent failure on one device (e.g. uninstalled
app, stale token) never affects delivery to that same user's other devices; each is tracked and retried on
its own backoff schedule.

## Real push delivery — current status (read before building push-permission UI)

Live-verified this session (2026-08-19): the code path is complete and correct up to the provider
boundary — a registered device with no real APNs/FCM/VAPID credentials configured server-side gets a
`PENDING`/retryable delivery with an honest `"APNs credentials not configured"` / `"FCM credentials not
configured"` error, never a silent drop and never a false success. **As of this writing, no real push
provider credentials are wired into any environment** — see
`docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md §5/§6` for the full status and the (structurally
genuine, currently unwired) credential material found in this repo's history. Practically: registering a
device token today is safe and fully functional (the row is created, visible to admins, and will start
receiving real push the moment credentials are provisioned with zero client-side changes needed) — but
don't promise "you'll get a push notification" in product copy until that's confirmed live with a real
device.

## Data models

```ts
interface InAppNotification {
  id: string;                 // uuid
  notification_key: string;   // e.g. "workflow_failed", or "campaign_adhoc_<campaign_id>" for a manual send
  title: string;
  body: string;
  icon_url: string | null;
  action_url: string | null;
  is_read: boolean;
  read_at: string | null;     // ISO 8601
  created_at: string;         // ISO 8601
  category: "activity" | "billing" | "security" | "account" | null;  // 2026-12-23, see "Categories"
}

interface NotificationPreferences {
  marketing_opt_in: boolean;               // default false
  optional_channels: {
    email: boolean; push: boolean; in_app: boolean; sms: boolean;
  };                                        // all default true except where explicitly opted out
}

interface DeviceToken {
  id: string;
  platform: "IOS" | "ANDROID" | "WEB";
  device_id: string;
  is_valid: boolean;          // flips false server-side on a permanent provider failure — see above
  last_used_at: string | null;
  created_at: string;
  // `credential` is never present in any response, ever.
}
```

## Key facts a frontend engineer must not miss

1. **This service now exists — [Chapter 18 §18.4](../frontend-handbook/18-not-implemented.md#184-notifications)
   of the companion handbook is stale.** There is a real notification feed, real preferences, real device
   tokens.
2. **`GET /notifications/preferences` always returns a fully-populated default, never a 404 or empty
   state** — the row is materialized on first read.
3. **`optional_channels` PATCH is a merge, not a replace** — send only the keys you're changing.
4. **MANDATORY-tier notifications have no opt-out anywhere** — don't build a toggle implying one exists.
5. **`MARKETING` defaults to opt-**out**-required (`marketing_opt_in: false`)** — the opposite default from
   the `OPTIONAL` tier's per-channel opt-**in**-by-default. Don't conflate the two in a settings UI copy.
6. **Device-token registration is an upsert, keyed on `(you, device_id)`** — re-register on rotation, don't
   delete-then-recreate.
7. **A device silently going invalid is not observable from the creator side today** — there is no live
   "is my push actually working" check available to the creator app; re-register defensively on app
   launch instead.
8. **Real push delivery to a physical device is not yet production-verified** (no real provider
   credentials wired anywhere as of this writing) — the registration flow is fully safe and functional
   regardless, and requires zero frontend changes once that's resolved server-side.
