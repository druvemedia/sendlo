# Data Models & TypeScript Interfaces

This section documents every response shape actually returned by the API, plus the underlying
database models where they clarify frontend-relevant behavior (e.g. what's nullable, what triggers a
uniqueness conflict). Fields marked **internal only** are never serialized into an API response —
they're documented so you understand *why* certain behaviors happen (e.g. why a duplicate keyword is
rejected), not because your frontend will ever see them directly.

## Shared envelope

```ts
interface APIResponse<T> {
  success: boolean;
  message: string;
  data: T | null;
  errors: Array<{ field?: string; message: string; code?: string; type?: string }>;
  metadata: {
    request_id: string | null;
    page: number | null;
    page_size: number | null;
    total: number | null;
  } | null;
}
```
`errors[].field` appears for request-validation errors (422); `errors[].code` appears for
`AppException`-raised errors (401/403/404/409/429/502) as a machine-readable code — see
[Error Handling](05-errors-realtime-pagination-uploads.md#7-error-handling) for the full catalog.
`metadata.page`/`page_size`/`total` are populated by the ten paginated list endpoints and `null`
everywhere else; `metadata.request_id` is set on error responses (corrected 2026-10-03 — see
[§10 Pagination](05-errors-realtime-pagination-uploads.md#10-pagination) and
[§7](05-errors-realtime-pagination-uploads.md#7-error-handling)).

---

## auth-service models

### User (`GET /me` → `UserResponse`)

| Field | Type | Nullable | Editable via API | Notes |
|---|---|---|---|---|
| `id` | `string` (UUID) | no | no | Stable identity; this is the JWT `sub` claim |
| `name` | `string` | no | **yes** — `PATCH /me` | Set at registration, editable afterward (Profile Management) |
| `email` | `string \| null` | yes | indirectly, via `email/change/start`+`verify` | `null` only while `onboarding_required`: an account just created from a mobile number |
| `onboarding_required` | `boolean` | no | no (derived: the account has no email) | `true`: show only the [onboarding step](01-authentication.md#31-finishing-a-new-account). Absent on older backends: treat as `false` |
| `phone` | `string \| null` | **yes** | indirectly, via `phone/change/start`+`verify` | Null for a Google-only account that hasn't added a phone yet |
| `avatar_url` | `string \| null` | **yes** | yes — `POST`/`DELETE /me/avatar` | Always a Sendlo-hosted MinIO URL, even when sourced from Google — see Profile Management in [§02](02-api-reference.md) |
| `is_active` | `boolean` | no | no (no self-service deactivation endpoint) | A `false` account cannot log in (`401 Invalid credentials`, same message as any other login failure) |
| `email_verified` | `boolean` | no | no (derived from `email_verified_at is not null`) | Feeds the capability gate |
| `phone_verified` | `boolean` | no | no (derived) | Feeds the capability gate; **false is normal** for a Google-only account |
| `google_linked` | `boolean` | no | no (derived from `google_id is not null`) | Toggle `google/callback` (link) / `google/unlink` |
| `apple_linked` | `boolean` | no | no (derived from a linked Apple ID in `auth.user_identities`) | Additive (Sign in with Apple). Toggle `apple/link` / `apple/unlink`; always `false` while the feature is disabled |
| `created_at` | `string` (ISO 8601) | no | no | |

```ts
interface User {
  id: string;
  name: string;
  email: string | null;       // null only while onboarding_required
  onboarding_required: boolean;
  phone: string | null;
  avatar_url: string | null;
  is_active: boolean;
  email_verified: boolean;
  phone_verified: boolean;
  google_linked: boolean;
  apple_linked: boolean;      // additive — treat as optional/false on older backends
  created_at: string;
}
```

> **Internal-only fields you will never see in a response** (for context, not integration):
> `password_hash`, `google_id`, `email_verified_at`/`phone_verified_at` (raw timestamps — the API
> only exposes the derived booleans), `deleted_at` (soft-delete marker).

### Session (`GET /sessions` → `SessionResponse[]`)

```ts
interface Session {
  id: string;                  // UUID — auth.sessions.id, also the JWT's `sid` claim for that device
  device_name: string | null;  // client-supplied at login, free-form
  browser: string | null;      // server-parsed from User-Agent
  os: string | null;           // server-parsed from User-Agent
  login_method: "PHONE_OTP" | "GOOGLE" | "APPLE" | "EMAIL_PASSWORD" | "PHONE_PASSWORD"; // the last two: old rows only
  created_at: string;
  last_seen_at: string | null; // updated on every /refresh for this session
  is_current: boolean;         // true iff this session's id === the calling request's own JWT sid
}
```

### LoginHistoryEntry (`GET /login-history` → array, **different shape from `Session`**)

```ts
interface LoginHistoryEntry {
  browser: string | null;
  os: string | null;
  login_method: string;
  created_at: string;
  last_seen_at: string | null;
  active: boolean;              // revoked_at is null — NOT the same concept as is_current
}
// No `id`. No `is_current`. Do not reuse the Session interface for this endpoint.
```

### TokenResponse (login / register / refresh / google-callback)

```ts
interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;   // seconds
}
```

### RegistrationStepResponse

```ts
interface RegistrationStep {
  registration_id: string;   // opaque signed token — never parse, only store/replay
  next_step: "verify_otp" | "add_missing_identifier" | "complete";
}
```

---

## instagram-service models

### InstagramAccount (`GET /accounts`, `GET /oauth/callback` success → `InstagramAccountResponse`)

> **Correction**: `facebook_page_id` has been **removed** — Instagram OAuth no longer goes through a
> Facebook Page (Instagram Login / Business Login for Instagram directly, see
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md)).
> Seven profile-enrichment fields have been **added**. This table and interface were stale against an
> earlier flow — both are corrected below.

Backed by `instagram.instagram_accounts`.

| Field | Type | Nullable | Notes |
|---|---|---|---|
| `id` | `string` (UUID) | no | Sendlo's own id — this is what you pass as `instagram_account_id` when creating an automation |
| `instagram_user_id` | `string` | no | Meta's IG user id |
| `username` | `string \| null` | yes | May be null if Meta didn't return it |
| `account_type` | `"BUSINESS" \| "MEDIA_CREATOR" \| "PERSONAL" \| null` | yes | Mirrors Meta's Graph API values verbatim |
| `name` | `string \| null` | yes | Profile display name |
| `profile_picture_url` | `string \| null` | yes | Meta CDN URL, refreshed on the same 24h schedule as the other profile fields |
| `followers_count` | `number \| null` | yes | |
| `media_count` | `number \| null` | yes | |
| `biography` | `string \| null` | yes | |
| `website` | `string \| null` | yes | |
| `profile_refreshed_at` | `string \| null` | yes | ISO 8601 — when the six fields above were last fetched from Meta |
| `connected` | `boolean` | no | `false` after disconnect — the row is **never deleted**, only flagged |
| `token_expires_at` | `string \| null` | yes | `null` if Meta didn't return an expiry (rare); a long-lived token is ~60 days |
| `created_at` | `string` | no | |

```ts
interface InstagramAccount {
  id: string;
  instagram_user_id: string;
  username: string | null;
  account_type: "BUSINESS" | "MEDIA_CREATOR" | "PERSONAL" | null;
  name: string | null;
  profile_picture_url: string | null;
  followers_count: number | null;
  media_count: number | null;
  biography: string | null;
  website: string | null;
  profile_refreshed_at: string | null;
  connected: boolean;
  token_expires_at: string | null;
  created_at: string;
}
```

> **Internal-only, never serialized**: `access_token` (Fernet-encrypted at rest — never leaves the
> database, let alone the API), `business_account_id`, `last_refreshed_at`.

### CreatorMedia (`GET /accounts/{id}/media`, `POST /accounts/{id}/media/sync`, `GET /media/{id}` → `CreatorMediaResponse`) — new, was previously undocumented in this reference

Backed by `instagram.creator_media`. See [§02 API Reference](02-api-reference.md#get-accountsaccount_idmedia--new-not-yet-in-this-reference)
for the endpoints themselves.

| Field | Type | Nullable | Notes |
|---|---|---|---|
| `id` | `string` (UUID) | no | |
| `instagram_account_id` | `string` (UUID) | no | |
| `platform` | `"INSTAGRAM"` | no | Modeled as a string for future non-Instagram platforms |
| `platform_media_id` | `string` | no | Meta's own media id |
| `caption` | `string \| null` | yes | |
| `media_type` | `"IMAGE" \| "VIDEO" \| "CAROUSEL_ALBUM" \| null` | yes | |
| `media_product_type` | `"FEED" \| "REELS" \| "STORY" \| null` | yes | **A Reel is `media_product_type === "REELS"`, never `media_type`** — `media_type` alone never distinguishes a Reel from a regular video post |
| `media_url` | `string \| null` | yes | **Temporary, expiring Meta CDN URL** — see note below |
| `thumbnail_url` | `string \| null` | yes | **Temporary, expiring Meta CDN URL** — see note below |
| `permalink` | `string \| null` | yes | Stable link to the post on instagram.com — never expires |
| `posted_at` | `string \| null` | yes | ISO 8601 — when originally posted to Instagram |
| `like_count` | `number \| null` | yes | |
| `comments_count` | `number \| null` | yes | |
| `created_at` | `string` | no | ISO 8601 — when Sendlo synced it, not when originally posted |

```ts
interface CreatorMedia {
  id: string;
  instagram_account_id: string;
  platform: "INSTAGRAM";
  platform_media_id: string;
  caption: string | null;
  media_type: "IMAGE" | "VIDEO" | "CAROUSEL_ALBUM" | null;
  media_product_type: "FEED" | "REELS" | "STORY" | null;
  media_url: string | null;
  thumbnail_url: string | null;
  permalink: string | null;
  posted_at: string | null;
  like_count: number | null;
  comments_count: number | null;
  created_at: string;
}
interface MediaListResult { items: CreatorMedia[]; total: number; }
interface MediaSyncResult { synced_count: number; items: CreatorMedia[]; }
```

> **`media_url`/`thumbnail_url` expire — `permalink` does not.** A dedicated backend worker
> (`media_url_refresh_worker`, ~20h cadence, independent of the 24h profile-refresh cadence above)
> automatically re-fetches these two URLs from Meta before they go stale, so a normal `GET` call
> reflects a reasonably current URL without any frontend action needed. **There is no field in this
> response indicating when they were last refreshed** — do not persist `media_url`/`thumbnail_url` in a
> long-lived client cache (`AsyncStorage`, a local DB, etc.) expecting them to remain valid; treat them
> as good only for the lifetime of the response you just received, and re-fetch rather than reuse an
> old value across app sessions.

### InstagramStatus (`GET /instagram/status`)

```ts
interface InstagramStatus {
  connected: boolean;
  username: string | null;
  account_type: string | null;
  token_valid: boolean;
  webhook_subscribed: boolean;   // always mirrors `connected` today — not an independent signal
}
```

### ConnectResponse (`POST /oauth/connect`)

```ts
interface ConnectResponse { authorization_url: string; }
```

### MessageDelivery — **internal only, no API exposure**

Backed by `instagram.message_deliveries`. There is **no endpoint that returns this to the frontend** —
no "delivery log" / "sent DMs" screen exists in the current API surface, even though the data (who got
messaged, when, with what, and whether it succeeded) is fully tracked server-side. If your product
needs a "DM delivery history" UI, **that endpoint does not exist yet** — this table is documented here
only so you know the data already exists server-side, in case you're scoping a new endpoint to expose
it:

```ts
// NOT an API response today — internal table shape, for context only
interface MessageDeliveryRow {
  id: string;
  event_id: string;              // idempotency key
  automation_id: string;
  user_id: string;
  instagram_account_id: string;
  recipient_id: string;          // commenter's Instagram id
  matched_keyword: string;
  message: string;               // fully rendered (placeholders already substituted)
  link: string | null;
  comment_created_at: string;
  status: "PENDING" | "SENT" | "FAILED";
  attempts: number;
  last_error: string | null;
  next_retry_at: string | null;
  sent_at: string | null;
  meta_message_id: string | null; // Meta's own message id, once sent
  created_at: string;
  updated_at: string;
}
```

---

## automation-service models

### Automation (`AutomationResponse` — every automation-service endpoint)

Backed by `automation.automations`.

| Field | Type | Nullable | Editable (PATCH) | Notes |
|---|---|---|---|---|
| `id` | `string` (UUID) | no | no | |
| `user_id` | `string` (UUID) | no | no | Owner — used for the ownership check, not itself meaningful to render |
| `instagram_account_id` | `string` (UUID) | no | **no** — not in `AutomationUpdateRequest` at all | Set only at creation; to "move" a rule to a different account, delete and recreate it |
| `trigger_type` | `string` | no | no | Always `"COMMENT"` today — the only trigger type that exists |
| `keyword` | `string` | no | yes | As entered (not lowercased in the response — see normalization note below). Always populated even for `ANY_COMMENT`, which defaults it to `"Any comment"` if omitted — see the ANY_COMMENT section below |
| `match_type` | `"EXACT" \| "CONTAINS" \| "STARTS_WITH" \| "ENDS_WITH" \| "REGEX" \| "ANY_COMMENT"` | no | yes | |
| `message_template` | `string` | no | yes | Raw template, **not** rendered — placeholders like `{{username}}` are substituted only at send time |
| `link` | `string \| null` | yes | yes (send `null` explicitly to clear) | |
| `enabled` | `boolean` | no | yes | |
| `priority` | `number` | no | yes | Higher runs first when multiple automations on the same account could match the same comment. **Only the single highest-priority matching automation ever fires** — this is not additive. Since `ANY_COMMENT` matches every comment, if you also have keyword automations on the same account, give them a higher `priority` than any `ANY_COMMENT` automation, or the catch-all will win every time and the keyword rules will never fire. **Tie-break, fixed by a recent bug fix**: two matching automations with the *same* `priority` used to resolve in Postgres's unspecified row order — the same comment could silently match a different automation across requests with no data change. It's now deterministic: `priority DESC, created_at DESC, id DESC` — among ties, the **most recently created** automation wins. Don't rely on tie-breaking as a design choice (give automations genuinely distinct priorities if order matters to the creator), but do know it's now stable if a UI needs to explain "why did this one fire." |
| `cooldown_seconds` | `number` | no | yes | `0` = no cooldown; enforced per (automation, commenter) pair in Redis |
| `max_triggers_per_user` | `number \| null` | yes | yes (send `null` explicitly to clear) | Lifetime cap per commenter, enforced in Redis with no TTL |
| `dry_run` | `boolean` | no | yes | When true, a match is logged but **no DM is ever sent** — useful for testing a rule |
| `version` | `number` | no | no (server-managed, optimistic locking) | Bumped on every successful update; a stale `version` on write causes `409 Conflict` |
| `created_at` | `string` | no | no | |
| `updated_at` | `string` | no | no | |

> **Correction — this interface was stale**: `instagram_media_id`, `media_scope`, `workflow_id`,
> `workflow_version`, and `follow_gate_enabled` were missing below (added when this backend's workflow
> engine and Follow Gate feature shipped — see
> [`WORKFLOW_ENGINE_INTEGRATION.md`](../WORKFLOW_ENGINE_INTEGRATION.md), one level up from this
> directory, for the full contract those five fields are part of). All five are now included.

```ts
type MatchType = "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX" | "ANY_COMMENT";
type MediaScope = "ALL_MEDIA" | "SPECIFIC_MEDIA";

interface Automation {
  id: string;
  user_id: string;
  instagram_account_id: string;
  trigger_type: string;           // always "COMMENT" today
  keyword: string;
  match_type: MatchType;
  message_template: string;
  link: string | null;
  instagram_media_id: string | null;  // CreatorMedia.platform_media_id; null when media_scope is ALL_MEDIA
  media_scope: MediaScope;             // server-derived from instagram_media_id, never client-set directly
  workflow_id: string | null;          // read-only; set once a workflow has been published for this automation
  workflow_version: number | null;     // read-only, denormalized Workflow.version
  follow_gate_enabled: boolean;        // read-only, derived — true iff the published workflow has an active
                                        // FOLLOW_GATE step. Correction: no longer an env-var flag — publishing
                                        // requires the creator's plan to have `features.workflow.follow_gate: true`
                                        // (see PlanFeatures below), checked at both publish AND every execution —
                                        // see WORKFLOW_ENGINE_INTEGRATION.md's FOLLOW_GATE section
  enabled: boolean;
  priority: number;
  cooldown_seconds: number;
  max_triggers_per_user: number | null;
  dry_run: boolean;
  version: number;
  created_at: string;
  updated_at: string;
}

interface AutomationCreateInput {
  instagram_account_id: string;
  keyword?: string;                     // required for every match_type EXCEPT "ANY_COMMENT" — see below
  match_type?: MatchType;               // default CONTAINS
  message_template: string;
  link?: string | null;
  priority?: number;                    // default 0
  cooldown_seconds?: number;            // default 0
  max_triggers_per_user?: number | null;
  dry_run?: boolean;                    // default false
}

// All optional — only send the fields that changed
interface AutomationUpdateInput {
  keyword?: string;
  match_type?: MatchType;
  message_template?: string;
  link?: string | null;
  priority?: number;
  cooldown_seconds?: number;
  max_triggers_per_user?: number | null;
  dry_run?: boolean;
  enabled?: boolean;
}
```

#### `ANY_COMMENT` — match every comment, no keyword required

`match_type: "ANY_COMMENT"` matches every valid incoming comment unconditionally — plain text, emoji-only,
mixed text+emoji, punctuation-only, all of it. It never inspects `keyword` for matching purposes.

- **`keyword` is optional when creating/updating with `match_type: "ANY_COMMENT"`.** If omitted, the
  server stores a display label, `"Any comment"`, in its place. You may also supply your own label (e.g.
  `"Catch all comments"`) — it's stored verbatim and shown back in `keyword`, but still never affects
  matching.
- **The UI should hide or disable the keyword input** when `ANY_COMMENT` is selected, and show the
  effective label (default or custom) as read-only/placeholder text instead — there's no "invalid keyword"
  state to validate against for this mode.
- **When switching an automation's `match_type` AWAY from `ANY_COMMENT`** to any keyword-based type
  (`EXACT`/`CONTAINS`/etc.), **always send a real `keyword` in the same request.** If you omit it, the
  automation's existing stored value (which may be the auto-generated `"Any comment"` label) is reused as
  the new keyword — which usually isn't what the creator intended. Require a real keyword input in the UI
  before allowing that particular mode switch to submit.
- **Priority still applies** (see the `priority` row above) — `ANY_COMMENT` does not automatically defer to
  keyword automations. Surface a warning in the automation builder when a creator saves an `ANY_COMMENT`
  automation while keyword automations exist on the same account, e.g.: *"Any comment matches every
  comment. Automations with a higher priority number are checked first — set this lower than your specific
  keyword automations if you want them to take precedence."*
- Only one *active* `ANY_COMMENT` automation with the same effective `keyword` label can exist per account
  (or per specific media, if media-scoped) — this reuses the same uniqueness rule described below, so a
  second `ANY_COMMENT` automation needs a distinct custom label to coexist with the first.

#### Keyword normalization & the uniqueness constraint

For every `match_type` except `REGEX`, the backend keeps a `normalized_keyword` internally (casefolded,
Unicode-NFKD-normalized, control-characters stripped — so `"Link"`, `" link "`, and diacritic variants
all collide) and enforces **one active automation per `(instagram_account_id, normalized_keyword)`
pair** — a second automation on the same account with a colliding normalized keyword is rejected with
`409 Conflict` at both create and update time. For `REGEX`, the raw pattern string (lowercased, not
otherwise transformed — lowercasing a pattern like `[A-Z]` would silently change its meaning if it were
normalized further, so it isn't) is what's compared for this same uniqueness check; it does not affect
*matching* behavior, only prevents two identical-looking regex rules on one account.

**Frontend implication**: don't pre-validate uniqueness client-side by comparing raw `keyword` strings
against the list from `GET /automation` — two visually different strings (`"Link"` vs `"link"`) will
still collide server-side. Just attempt the create/update and handle the `409`.

#### REGEX safety

A `REGEX` automation's `keyword` is validated for **compilability** at create/update time
(`re.compile`) — an invalid pattern is rejected immediately with `422` (`InvalidRegex`). At actual
match time, the comment-matching worker runs the regex in a **separate OS process** with a hard
1.5-second wall-clock timeout, specifically to survive a catastrophic-backtracking pattern that somehow
still compiled but pathologically matches against real input — a match that exceeds the timeout is
treated as **no match** (fails closed), not an error. This is backend-internal defense; nothing for the
frontend to build around beyond knowing that an extremely slow regex will simply never fire, silently.

---

## Domain events (RabbitMQ — not HTTP responses, but shape the data your polling/UI reflects)

These are never sent to the frontend directly (the only WebSocket relays WhatsApp inbox events, not
these domain events — see
[§9 Real-Time Features](05-errors-realtime-pagination-uploads.md#9-real-time-features)), but
understanding their shape clarifies *why* polling `GET /instagram/status` or `GET /automation` a few
seconds after an action shows updated state.

```ts
interface BaseEvent {
  event_id: string;
  event_name: string;
  event_version: number;         // always 1 today
  correlation_id: string | null;
  occurred_at: string;
}

interface InstagramAccountConnectedEvent extends BaseEvent {
  event_name: "instagram_account.connected";
  user_id: string; instagram_account_id: string; instagram_user_id: string; username: string | null;
}
interface CommentReceivedEvent extends BaseEvent {
  event_name: "comment.received";
  instagram_account_id: string; media_id: string; comment_id: string;
  commenter_instagram_id: string; comment_text: string; commenter_username: string | null;
}
interface AutomationMatchedEvent extends BaseEvent {
  event_name: "automation.matched";
  automation_id: string; user_id: string; instagram_account_id: string; comment_id: string;
  recipient_id: string; matched_keyword: string; message: string; link: string | null;
  dry_run: boolean; comment_created_at: string;
}
interface DMSentEvent extends BaseEvent {
  event_name: "dm.sent";
  automation_id: string; user_id: string; instagram_account_id: string; recipient_id: string;
  delivery_id: string; meta_message_id: string | null; success: boolean; error_message: string | null;
}
interface LinkClickedEvent extends BaseEvent {
  // Reserved for a future click-tracking feature. Defined but NEVER published by anything today.
  event_name: "link.clicked";
  automation_id: string; recipient_instagram_id: string; url: string;
}
interface UserRegisteredEvent extends BaseEvent {
  event_name: "user.registered";
  user_id: string; email: string | null; phone: string | null; // no email yet when created from a mobile number
}
interface UserLoggedInEvent extends BaseEvent {
  event_name: "user.logged_in";
  user_id: string; session_id: string; ip_address: string | null; auth_method: string | null;
}
interface AuthSecurityEvent extends BaseEvent {
  // Published on every security-relevant account change. Nothing consumes this yet (no
  // notification/audit-dashboard service exists) — see Event Flow.
  event_name: "auth.security_event";
  user_id: string;
  action: "PASSWORD_CHANGED" /* old events only */ | "EMAIL_CHANGED" | "PHONE_CHANGED" | "GOOGLE_LINKED"
        | "GOOGLE_UNLINKED" | "SESSIONS_REVOKED" | "LOGIN_FAILED";
  ip_address: string | null;
}
interface CapabilityChangedEvent extends BaseEvent {
  event_name: "capability.changed";
  user_id: string; email_verified: boolean; phone_verified: boolean; has_credential: boolean;
}
interface InstagramStatusChangedEvent extends BaseEvent {
  event_name: "instagram_status.changed";
  user_id: string; connected: boolean; token_expired: boolean;
}
```
