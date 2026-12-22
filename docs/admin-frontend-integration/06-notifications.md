# 6. Notifications — Super Admin Notification Control Plane

> **New chapter.** A full `notification-service` plus its entire admin-service proxy layer
> (`/api/v1/admin/notifications/*`) now exist in this repository — none of this was covered anywhere in
> this handbook before. Built across 9 internal implementation gates plus a final production-readiness
> review; every claim below is traceable to `admin-service/app/api/v1/notifications.py` and
> `notification-service/app/**`. See `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md` for the full
> audit trail, live end-to-end verification record, and current known limitations (most notably: **Push
> notification delivery to a real device is not yet production-verified** — read that report's §5 before
> building any "push sent successfully" UI).

## 6.1 What this is, in one paragraph

Everything in this chapter lives under `/api/v1/admin/notifications/*` on **admin-service** (not a direct
call to notification-service — same "admin-service is the one public admin gateway" pattern as every
other domain in this handbook). It's a thin, RBAC-gated proxy: admin-service adds permission checks and
audit logging, notification-service does the actual work and aggregation. This chapter covers: template
authoring + versioning, rule management, delivery history/retry, manual campaigns, the dashboard/
analytics/health views, notification-scoped audit logs, and per-user preference/device-token visibility.
The **creator-facing** side of this same platform (a creator's own preferences, device registration, and
in-app feed) is a completely different, non-admin API — see
[frontend-integration Chapter 11](../frontend-integration/11-notification-service.md).

## 6.2 RBAC — three permission codes, read this before gating any screen

| Code | Grants | Default roles |
|---|---|---|
| `notifications.read` | Every `GET` route in this chapter (templates, versions, rules, deliveries, campaigns, dashboard, audit-logs, user-visibility) | `ADMIN`, `SUPPORT`, `FINANCE`, `OPERATIONS` (not `ANALYST`) |
| `notifications.write` | Template/version authoring (create/publish/rollback/preview/test-send), rule create/update, delivery retry, campaign **creation** and audience **estimation** | `ADMIN` only |
| `notifications.send` | **Only** committing a DRAFT campaign to actually send (`POST /campaigns/{id}/send`) and cancelling one (`POST /campaigns/{id}/cancel`) | **`SUPER_ADMIN` only** — zero explicit role grants, same "irreversible platform-wide action" tier as `users.hard_delete` |

**The `notifications.send` split is the one thing to get right in the UI**: an `ADMIN` (who has
`notifications.write`) can build a campaign end-to-end — pick a segment, estimate the audience, write the
content, save it as a DRAFT — and will get a real `403` the moment they try to actually commit it to send
or cancel it. **Show the "Send Campaign" / "Cancel Campaign" buttons only to `SUPER_ADMIN`**, not to
anyone with `notifications.write` — don't infer send-capability from write-capability anywhere in this
domain, unlike most of the rest of this admin panel where `.write` is the only gate that matters.

Following this handbook's own [Chapter 2](02-rbac-and-permissions.md#22-gating-routes-and-ui) convention:
gate route access AND button/menu visibility off these codes from `GET /admin/me`'s permission list, never
off role name.

## 6.3 Templates & versions — `/notifications/templates/*`

A **template** is one row per `(notification_key, channel)` pair — e.g. `workflow_failed`/`EMAIL` and
`workflow_failed`/`PUSH` are two separate templates sharing one logical notification. The actual editable
content lives on **versions**: exactly one version per template can be `PUBLISHED` at a time (enforced by
a DB constraint, not just application logic), and publishing a new version automatically archives whatever
was published before — there is no manual "unpublish" step.

### `GET /notifications/templates`

| | |
|---|---|
| **Auth** | `notifications.read` |
| **Params (query)** | `page`, `page_size` (max 100), `category?`, `channel?` |

`category` is one of `AUTHENTICATION`, `ONBOARDING`, `AUTOMATION`, `BILLING`, `PRODUCT`, `SECURITY`.
`channel` is one of `EMAIL`, `PUSH`, `IN_APP`, `SMS` (SMS templates can exist but nothing dispatches to
that channel today — see §6.11). Response is a page of:
```ts
interface NotificationTemplate {
  id: string; notification_key: string; channel: "EMAIL" | "PUSH" | "IN_APP" | "SMS";
  name: string; category: string; preference_tier: "MANDATORY" | "OPTIONAL" | "MARKETING";
  is_system: boolean;   // system templates (OTP/security) — never deletable, tier can never downgrade below MANDATORY (enforced server-side, not surfaced as a route today)
  created_at: string; updated_at: string;
}
```

### `POST /notifications/templates` — `notifications.write`

Body: `{ notification_key, channel, name, category, preference_tier, is_system?: boolean }`. Creates the
template shell only — **no content yet**, and therefore nothing renderable/sendable until a version is
created and published (§6.4). `(notification_key, channel)` must be unique — a duplicate returns a
conflict.

### `GET /notifications/templates/{id}` / `GET /notifications/templates/{id}/versions`

Detail and full version history (every version ever created, not just the published one — `status` is one
of `DRAFT`/`PUBLISHED`/`ARCHIVED` per version, `version_number` auto-increments).

## 6.4 Draft → publish → rollback → preview → test-send

This is the actual authoring workflow — read this section before wiring up a template editor.

### `POST /notifications/templates/{id}/versions` — `notifications.write`

Body: `{ "content": { ... } }` — always creates a new `DRAFT` version (never mutates an existing one).
**`content`'s shape depends on the template's `channel`, validated server-side at save time**:

```ts
type EmailContent = {
  subject: string; preheader?: string;
  blocks: Array<
    | { type: "heading"; text: string }
    | { type: "text"; text: string }
    | { type: "button"; label: string; url: string }
    | { type: "divider" }
    | { type: "footer" }
  >;
};
type InAppContent = { title: string; body: string; icon?: string; action_url?: string };
type PushContent  = { title: string; body: string; deep_link?: string; image_url?: string };
```

Only these five EMAIL block types are implemented today (`heading`/`text`/`button`/`divider`/`footer`) —
a block of any other `type` is rejected at save time with a `422`, not silently dropped. Every string
field goes through `{{variable}}` substitution (see below) then HTML-escaping for EMAIL specifically — a
variable's value can never inject markup of its own.

**`{{variable}}` tokens are validated against a fixed per-`notification_key` allowlist, save-time, not
render-time**: using an unlisted token is a `422` the moment you try to save the version, with the exact
allowed set in the error message. There is currently no `GET` endpoint that returns "the allowlist for key
X" directly — the error message on a rejected save is the practical way to discover it today, or ask
backend for the current `NOTIFICATION_VARIABLE_ALLOWLIST` contents for a given `notification_key` if
you're building an editor that should proactively list valid tokens rather than reactively erroring.

### `POST /notifications/templates/{id}/versions/{version_id}/publish` — `notifications.write`

Publishes this version; whatever was previously `PUBLISHED` (if anything) is automatically archived in
the same operation. This is a real, audited, admin-service-logged action.

### `POST /notifications/templates/{id}/versions/{version_id}/rollback` — `notifications.write`

**Not a revert-in-place** — "rollback" creates a **new** version with the old content and publishes *that*,
preserving full version history (you'll never lose the version you rolled back from). Response shape and
message: `"Rolled back (published as a new version)"` — surface that copy or similar so an admin
understands version history grew by one, it didn't shrink.

### `POST /notifications/templates/{id}/preview` — `notifications.read` (yes, read, not write)

Body: `{ "version_id"?: string, "variables"?: object }`. Renders content with sample variables **without
sending or persisting anything** — omit `version_id` to preview the currently-published version. Safe to
call as often as you like while an admin is editing draft content in a form (pass the draft's own
in-progress `content` conceptually via a version you've already saved as DRAFT — there's no "preview raw
unsaved content" endpoint, so a live-preview UX needs a debounced auto-save-as-draft first).

### `POST /notifications/templates/{id}/test-send` — `notifications.write`, **EMAIL only**

Body: `{ "to_email": string, "variables"?: object }`. **Synchronous** — unlike every other send path in
this platform, a test-send renders and calls SMTP immediately and returns the real, final `SENT`/`FAILED`
result in the same response, never `PENDING`. This is deliberate: an admin testing a template wants
immediate pass/fail feedback, not "queued, check the delivery log later." A `FAILED` result (e.g. a real
SMTP rejection — observed live this session as a genuine Gmail rate-limit response) is a normal, expected
outcome to show inline, not a bug to retry automatically. **`channel !== "EMAIL"` returns a `422`** —
there is no test-send implementation for PUSH or IN_APP yet; grey out or hide the test-send action for
non-EMAIL templates.

## 6.5 Rules — `/notifications/rules/*`

A **rule** maps a trigger (a domain event name, or a fixed scheduled-check identifier) to a
`notification_key` + which channels fire. This is the data-driving layer that turns
"`workflow_step.failed` happened" into "send the `workflow_failed` template on EMAIL+IN_APP+PUSH."

### `GET /notifications/rules` — `notifications.read`

Params: `page`, `page_size`, `trigger_type?` (`EVENT` | `SCHEDULED_CHECK`), `enabled?` (boolean).
**`trigger_type=SCHEDULED_CHECK` is the "Scheduled notifications" admin view** — there's no separate
endpoint for it, it's this same list, filtered. The three real scheduled-check `trigger_source` values in
this system today: `subscription_expiring_soon`, `usage_threshold_reached`, `instagram_token_expiring_soon`.

```ts
interface NotificationRule {
  id: string; notification_key: string;
  trigger_type: "EVENT" | "SCHEDULED_CHECK";
  trigger_source: string;    // an event name (EVENT) or a fixed check id (SCHEDULED_CHECK)
  condition: object | null;  // reserved, currently unused by any seeded rule
  channels: string[];        // e.g. ["EMAIL", "IN_APP", "PUSH"]
  enabled: boolean;
  updated_by: string | null; // admin user id of the last PATCH, null if never edited
  created_at: string; updated_at: string;
}
```

### `POST /notifications/rules` — `notifications.write`

Body: `{ notification_key, trigger_type, trigger_source, channels, condition?, enabled? }` — `channels`
must reference channels that actually have a published template for that `notification_key`, or the rule
will simply never produce a delivery for that channel (not validated at rule-save time today — a rule
referencing a channel with no published template is a silent no-op for that channel, not a save-time
error).

### `PATCH /notifications/rules/{id}` — `notifications.write`

Body: `{ enabled?, channels?, condition? }` — **there is no `DELETE /rules/{id}` route.** Retiring a rule
means `PATCH { enabled: false }`, not deletion; don't build a delete/trash-can affordance for rules, there
is nowhere for it to call.

## 6.6 Deliveries — `/notifications/deliveries/*` — the "did it actually send" log

Every attempted send, across every channel and trigger source (event, scheduled check, campaign, or
test-send), is one row here. This is the single source of truth for delivery outcomes — nothing else in
the platform (not the campaign object, not the dashboard) stores a separate count; every aggregate is
computed live from this table.

### `GET /notifications/deliveries` — `notifications.read`

Params: `page`, `page_size`, `status?`, `channel?`, `notification_key?`, `recipient_user_id?`,
`campaign_id?`. **`campaign_id` is how you build a "who received this campaign" screen** — it's this same
list, filtered; there is no separate campaign-recipients endpoint.

```ts
interface NotificationDelivery {
  id: string; notification_key: string; channel: "EMAIL" | "PUSH" | "IN_APP" | "SMS";
  recipient_user_id: string | null;        // the real creator recipient — null for a test-send
  recipient_admin_user_id: string | null;  // set ONLY for a test-send (§6.4) — the admin's own id, never a creator
  campaign_id: string | null;
  triggering_event_id: string | null;
  status: "PENDING" | "SENDING" | "SENT" | "DELIVERED" | "FAILED" | "BOUNCED" | "SUPPRESSED";
  provider: string | null;              // "smtp" | "database" (in-app) | "apns" | "fcm" | "webpush"
  provider_message_id: string | null;
  attempts: number;
  next_retry_at: string | null;
  last_error: string | null;            // pre-scrubbed of any secret before it ever reaches this table — safe to render verbatim
  scheduled_for: string | null;
  sent_at: string | null; delivered_at: string | null; failed_at: string | null;
  created_at: string;
}
```

`SUPPRESSED` means the delivery was deliberately not sent — a correct, expected outcome, not a failure;
render it distinctly from `FAILED` in any delivery-log UI (a `FAILED` row is worth investigating/retrying,
a `SUPPRESSED` one is working as designed). It has two causes:

- **The recipient's own preference** (marketing opt-out, or a channel-specific opt-out). `last_error` is
  `null`.
- **Push delivery is switched off** for the whole platform (`NOTIFICATIONS_PUSH_ENABLED=false`, the default).
  PUSH rows only, every tier including mandatory. `last_error` is exactly
  `"push delivery disabled (NOTIFICATIONS_PUSH_ENABLED is off)"`. The row is never sent, not even after push
  is switched on.

Tell the two apart by `last_error`, not by `status`: show the switch reason as "Push switched off" rather
than as a user opt-out. While the switch is off, a PUSH row for a user who has also opted out carries the
switch reason.

**`recipient_user_id` and `recipient_admin_user_id` are mutually exclusive, different id spaces** — never
resolve a `recipient_admin_user_id` against your creator-user lookup, and vice versa.

### `POST /notifications/deliveries/{id}/retry` — `notifications.write`

Resets `attempts` to 0, clears `last_error`, sets `status` back to `PENDING` — the real background dispatch
worker (polling every 15s by default) picks it up on its next tick, **not synchronously**. **Read this
before building a "retry succeeded" toast**: this endpoint's `200` response means "successfully re-queued,"
not "successfully delivered" — the actual outcome only appears in the delivery log a few seconds later
(longer if the platform has a large pending backlog at that moment, since dispatch is oldest-first FIFO —
observed live this session). Poll or re-fetch the delivery a few seconds after retry, don't treat the
retry response itself as the final status.

**`409` while push is switched off.** Retrying a `FAILED` **PUSH** delivery while push delivery is switched off
(`NOTIFICATIONS_PUSH_ENABLED=false`, the default) returns `409` with the message
`Push delivery is disabled (NOTIFICATIONS_PUSH_ENABLED is off), so a PUSH delivery cannot be retried; it stays FAILED`.
Nothing is changed: the row stays `FAILED` with the same `attempts`, `last_error`, timestamps and device, and
no provider is contacted. Show the message as it is; the same retry works once push is switched on. EMAIL
and IN_APP retries are unaffected. A delivery that isn't `FAILED` (a `SUPPRESSED` one included) still gets
the existing `409` ("Only FAILED deliveries can be retried …"); that check comes first.

## 6.7 Campaigns — `/notifications/campaigns/*` — manual Super Admin broadcasts

A campaign is a one-off (or scheduled) manual send to a resolved set of users — the only way to reach
recipients outside of the automatic event/scheduled-check rules in §6.5.

### `POST /notifications/campaigns/estimate` — `notifications.write` — pure preview, creates nothing

Body: `{ "segment_filter": { ... } }`. Returns `{ "audience_estimate": number }` only. **`segment_filter`
vocabulary** (fields are AND-combined when more than one is present; `user_ids` is exclusive of all
others):

```ts
type SegmentFilter =
  | { user_ids: string[] }                                                    // explicit individual/multiple selection
  | {
      plan_id?: string; subscription_status?: string;                        // payment-service join
      instagram_connected?: boolean;                                          // instagram-service join
      usage_metric?: string; usage_threshold_percent?: number;                // usage-service join, default 80.0
    };
```
**A completely filterless segment (`{}`) is rejected with a `422`** — "broadcast to literally everyone" is
deliberately not supported; there is no "everyone" audience option to offer in a segment builder UI.

### `POST /notifications/campaigns` — `notifications.write` — creates a DRAFT, resolves the audience, sends nothing

Body: `{ name, channels, segment_filter, ad_hoc_content?: { [channel]: EmailContent | InAppContent | PushContent }, notification_key?, preference_tier?, scheduled_for?, idempotency_key }`.
Either supply `notification_key` (send using an existing published template) **or** `ad_hoc_content` (a
one-off, per-channel content blob using the same shapes as §6.4 — the backend turns this into a real,
synthetic, published template+version behind the scenes, so dispatch needs zero special-casing — but this
also means **ad-hoc campaign content cannot use `{{variables}}`** at all, since a synthetic key has no
variable allowlist entry).

**`idempotency_key` is a real safety net, not decoration**: re-posting the identical request with the same
key returns the **same** campaign, not a duplicate — if a "Create Campaign" button double-fires from a
flaky network, you get one campaign, not two. Generate a fresh UUID client-side per genuine new campaign
attempt (not per render).

The response is a real `DRAFT` campaign with a real, already-resolved `audience_estimate` — the audience
is frozen at this moment and never silently re-resolved later, even if the underlying segment's membership
changes before the campaign is actually sent.

### `GET /notifications/campaigns` / `GET /notifications/campaigns/{id}`

List (params: `page`, `page_size`, `status?`) and detail. **Detail response is shaped differently from
list** — it wraps the campaign plus a live-computed status breakdown:
```ts
interface CampaignDetail {
  campaign: NotificationCampaign;
  status_counts: { [status: string]: number };  // e.g. { SENT: 142, FAILED: 3, SUPPRESSED: 8 }, empty {} until dispatch has started
}
interface NotificationCampaign {
  id: string; name: string; created_by: string;   // the authoring ADMIN's id, not a recipient
  notification_key: string | null; ad_hoc_content: object | null;
  segment_filter: object; channels: string[];
  status: "DRAFT" | "SCHEDULED" | "SENDING" | "COMPLETED" | "CANCELLED" | "FAILED";
  scheduled_for: string | null; audience_estimate: number | null;
  cancelled_at: string | null; created_at: string; updated_at: string;
}
```
`status_counts` is computed live from the delivery log (§6.6) every time you fetch, never a stored/cached
counter — always accurate, but note it's genuinely `{}` (not all-zero keys) until the campaign worker's
first batch tick, which can take up to its poll interval (15s default) after committing to send.

### `POST /notifications/campaigns/{id}/send` — **`notifications.send`, SUPER_ADMIN only**

Body: `{ "confirmed"?: boolean }`. Commits a `DRAFT` to `SCHEDULED` (if `scheduled_for` was set and is in
the future) or straight to `SENDING`. **A resolved audience larger than the configured confirmation
threshold (100 by default) returns a real `409`** unless the body includes `{ "confirmed": true }` — this
is a genuine server-side safety gate, not just a client-side "are you sure" dialog; you must actually
resend with `confirmed: true` to push past it. Show the audience size from the campaign detail response in
your confirmation dialog so the number the admin confirms against matches what the server will enforce.

### `POST /notifications/campaigns/{id}/cancel` — **`notifications.send`, SUPER_ADMIN only**

Only meaningful for `DRAFT`/`SCHEDULED` campaigns (a `SENDING`/`COMPLETED` one has already dispatched some
or all of its batch and cannot be recalled — there is no partial-cancel/pause). Sets `status: CANCELLED`,
`cancelled_at` populated. The campaign **definition itself is never deleted** — cancelled campaigns remain
visible in the list/detail views permanently, for audit purposes.

## 6.8 Dashboard, channel stats, and provider/worker health — `/notifications/dashboard/*`

All three routes are `notifications.read`-gated, pure aggregation (no per-row payload, no PII), and
proxy straight through to notification-service's own live-computed numbers — same "owning service
aggregates, admin-service only adds RBAC" pattern as every other dashboard chapter in this handbook.

### `GET /notifications/dashboard/overview`

```ts
interface DashboardOverview {
  rules_by_trigger_type: { [trigger: string]: number };   // e.g. { EVENT: 21, SCHEDULED_CHECK: 8 }
  templates_by_channel: { [channel: string]: number };     // every channel key present even at 0
  campaigns_by_status: { [status: string]: number };
  deliveries_by_status: { [status: string]: number };
}
```
Every enum value is always present as a key, even at `0` — safe to render every bar/segment of a chart
without a "missing key" guard.

### `GET /notifications/dashboard/channels`

Params: `date_from?`, `date_to?` (ISO 8601 — omit both for the all-time breakdown). Returns
`{ date_from, date_to, breakdown: Array<{ channel, status, count }> }` — one row per
`(channel, status)` combination that actually occurred in range, not a dense matrix (a `(channel, status)`
pair with zero occurrences simply isn't in the array — don't assume every combination is present here,
unlike `dashboard/overview`'s enum-complete responses).

### `GET /notifications/dashboard/health` — provider/worker health, **never a credential**

```ts
interface NotificationHealth {
  providers_configured: { email: boolean; ios: boolean; android: boolean; web: boolean };
  pending_deliveries: number; failed_deliveries: number;
  oldest_pending_delivery_at: string | null;
  overdue_scheduled_campaigns: number;
}
```
`providers_configured` reports **only whether each provider has credentials configured, as a boolean** —
this route can never leak an APNs key, FCM service-account JSON, VAPID private key, or SMTP password,
by construction (verified live this session by grepping the response for known secret-field-name
patterns — zero matches). `pending_deliveries`/`oldest_pending_delivery_at` are a genuine, honest,
data-driven proxy for "is the dispatch worker keeping up" — **there is no real cross-service worker
heartbeat in this platform**, so this is intentionally the closest available signal, not a placeholder for
one. As of this writing, `ios`/`android`/`web` are `false` in every environment (no real push credentials
configured anywhere) — see the final readiness report §5/§6 for full status.

## 6.9 Notification-scoped audit logs — `GET /notifications/audit-logs`

`notifications.read`-gated. Params: `page`, `page_size`, `action?`, `target_id?`. **Distinct from the
platform-wide `GET /admin/audit-logs` route** (which is `audit_logs.read`-gated, a narrower permission
most notification-capable roles don't hold) — this one is pre-filtered server-side to exactly the four
notification-domain `target_type` values (`notification_template`, `notification_rule`,
`notification_delivery`, `notification_campaign`), so an `ADMIN`/`FINANCE`/`SUPPORT`/`OPERATIONS` user who
can see notification data but not the platform-wide trail still gets a real, scoped history view. Response
rows share the same shape as the platform-wide audit log (see
[Chapter 3.8](03-api-reference.md#38-audit-logs--audit-logs)) — `action` values you'll actually see:
`notification_template.created`, `notification_template.version_created`,
`notification_template.version_published`, `notification_template.rolled_back`,
`notification_template.test_sent`, `notification_rule.created`, `notification_rule.updated`,
`notification_delivery.retried`, `notification_campaign.created`, `notification_campaign.sent`,
`notification_campaign.cancelled`. `payload` never carries a credential or push token — verified live this
session by grepping every real payload for secret-shaped patterns.

## 6.10 Per-user preference & device-token visibility — `/notifications/users/{user_id}/*`

Two read-only support/diagnostic routes, `notifications.read`-gated, for "why isn't this specific creator
getting notified" support workflows.

### `GET /notifications/users/{user_id}/preferences`

Same shape as the creator-facing `GET /notifications/preferences` response (§11.2 of the companion
frontend chapter) — materializes defaults for a user who's never touched their own preference screen,
same as the creator-facing version.

### `GET /notifications/users/{user_id}/device-tokens`

Same `DeviceToken[]` shape as the creator-facing list — **`credential` is never present**, by construction
at the schema level (verified live this session with a real device token registered with a fake secret
value: the secret string never appeared anywhere in the response body). Shows **every** token including
invalidated ones (`is_valid: false`), unlike the dispatch pipeline's own internal query which only looks
at valid ones — useful for a support agent diagnosing "this user says they're not getting push" by seeing
a token that silently went invalid.

## 6.11 Things that don't exist yet — don't build against them

- **No SMS channel is wired to anything** — the `SMS` channel value exists in the type system (templates
  can be created with `channel: "SMS"`) but zero rules reference it and no SMS provider is implemented.
- **No rule DELETE** — only `enabled: false` (§6.5).
- **No test-send for PUSH or IN_APP** — EMAIL only (§6.4).
- **No campaign pause/resume** — only cancel, and only before it's finished sending (§6.7).
- **No live "is push actually configured and working end-to-end" check beyond the boolean in §6.8** — that
  boolean means "credentials are present," not "a real device has successfully received a push." See the
  final readiness report for the current, honest status.
- **No WebSocket/SSE for any of this** — dashboard/delivery/campaign screens need to poll, same limitation
  as the rest of this admin panel and the creator-facing app.

## Key facts an admin-frontend engineer must not miss

1. **`notifications.send` is a separate, `SUPER_ADMIN`-only gate from `notifications.write`** — show
   Send/Cancel campaign buttons only to `SUPER_ADMIN`, never infer send-capability from write-capability.
2. **Test-send is synchronous and EMAIL-only** — real immediate `SENT`/`FAILED`, never queued; hide the
   action for non-EMAIL templates.
3. **`campaign_id` on the deliveries list is the "who received this campaign" view** — no separate
   recipients endpoint exists.
4. **A retry's `200` means "re-queued," not "delivered"** — the real outcome lands in the delivery log a
   few seconds (or longer, under backlog) later.
5. **A completely filterless campaign segment is rejected** — there is no "send to everyone" option.
6. **`idempotency_key` genuinely prevents duplicate campaigns** on a retried/double-fired create request —
   generate a fresh one per real new attempt.
7. **A large audience requires an explicit `confirmed: true` resend on send** — a real server-side `409`,
   not just client-side UX.
8. **`providers_configured`/device-token responses can never leak a secret**, by construction — verified
   live, not just by code review.
9. **Push is not yet production-verified end-to-end** — every provider-configured flag is `false` in every
   environment as of this writing.
