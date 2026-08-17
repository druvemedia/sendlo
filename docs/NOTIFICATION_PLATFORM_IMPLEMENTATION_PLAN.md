# Notification Platform — Audit + Implementation Plan (Priority 2)

> **Status: APPROVED 2026-08-18 — GATE 2 COMPLETE, LIVE-VERIFIED (real Gmail SMTP relay, not a stub).**
> See the status notes appended to §15 steps 1 and 2 below for the full implementation/verification
> record. Gate 3 (in-app channel) has not started — awaiting explicit go-ahead, per the established
> one-gate-at-a-time discipline used throughout this project.

This document supersedes nothing in `docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md` — it is the
detailed elaboration of that document's Part G3 (architecture) and Part H2–H10 (refinements), which are
already-approved decisions (D6/D6a/D6b, approved 2026-08-17). Where this document adds schema/API/event
detail, it does not contradict those decisions; where a design choice here goes beyond what was already
decided, it is flagged explicitly in §17 as needing your confirmation.

---

## 1–3. Audit findings, existing functionality, and gaps

Two full-codebase audits were run (auth/payment/admin-service/shared-lib/infra, and automation/
instagram/usage/analytics-service/RabbitMQ). Findings below are organized as **what exists** vs. **what's
missing**, with exact file references, so nothing already built gets rebuilt.

### 1.1 What exists today (do not rebuild)

**auth-service owns 100% of the repo's actual "sending" code** — this is the only place a real email or
SMS leaves the system:
- `auth-service/app/services/email_sender.py` — `EmailSender`, raw SMTP via `aiosmtplib` (no SendGrid/SES/
  Mailgun anywhere in the repo). `send_otp_email(to, code)` and `send_security_notice(to, message)`; both
  hardcoded f-string bodies, no template file, no HTML.
- `auth-service/app/services/sms_sender.py` — `SmsSender`, MSG91 as pure SMS transport (`send_otp_sms`).
  MSG91's own OTP-generation API is *not* used — auth-service generates/hashes/verifies codes itself.
- `auth-service/app/services/otp_service.py` — `OtpService`, Redis-backed (not Postgres): atomic `SET NX
  EX` cooldown-as-mutex, per-identifier and per-IP daily rate limits, HMAC-SHA256 code hashing, attempt
  tracking. **Sending is fully synchronous** — the HTTP handler awaits the SMTP/MSG91 call inline before
  responding. No queue, no worker, no retry-on-provider-failure (a failure just propagates as an error to
  the caller).
- `auth-service/app/services/auth_service.py::_notify_best_effort` — fire-and-forget wrapper around
  `send_security_notice`, used for Google-link/unlink, password reset/changed, all-devices-logged-out.
  Swallows all exceptions. **No welcome/registration email exists** — `register_set_password` creates the
  user and publishes events but sends nothing.
- `auth-service/app/api/v1/internal_otp.py` — `/api/v1/internal/otp/{request,verify}`,
  `ADMIN_SERVICE_CREDENTIAL`-gated, used by admin-service's own admin-password-reset flow via a distinct
  `channel="admin_email"` Redis namespace.
- Config: `SMTP_HOST/PORT/USERNAME/PASSWORD/FROM_EMAIL/USE_TLS`, `MSG91_API_KEY/SENDER_ID/TEMPLATE_ID`,
  `OTP_LENGTH/EXPIRE_SECONDS/RESEND_COOLDOWN_SECONDS/MAX_ATTEMPTS/HMAC_SECRET/MAX_PER_DAY_PER_IDENTIFIER/
  MAX_PER_DAY_PER_IP` — all in `auth-service/.env.example` only. **No other service's `.env.example`
  references any messaging provider anywhere in the repo.**

**payment-service, admin-service, automation-service, instagram-service, usage-service,
analytics-service** — confirmed zero notification-sending code (exhaustive grep for
`notification|email|sms|mail|broadcast|announcement|alert` across every one). They are pure event
producers/consumers; nothing today turns a domain event into a human-facing message.

**shared-lib reusable primitives** (all directly reusable by a new service, following the exact pattern
every existing service already uses):
- `event_bus/` — `BaseEvent` envelope, `EVENT_REGISTRY`, `EventPublisher.publish()`, `EventConsumer.consume()`
  (typed deserialization + optional Redis idempotency lock, 7-day TTL, keyed
  `event_processed:{queue_name}:{event_id}`).
- `rabbitmq/` — `RabbitMQClient` (topic exchange `sendlo.events`, DLX `sendlo.dlx`), `dead_letter.py`
  (`dead_letter_queue_arguments()` / `declare_dead_letter_queue()` — DLQ is opt-in per consumer, not
  automatic; every existing consumer opts in).
- `templates/renderer.py` — `TemplateRenderer.render(template, variables)`: dumb `{{key}}` regex
  substitution, no Jinja2, no code execution surface. Currently used only for Instagram DM message
  templates (`WORKFLOW_SUPPORTED_VARIABLES`) — **this is the exact rendering primitive
  notification-service should reuse for its own message bodies**, not a new templating engine.
- `security/service_credential.py` — `build_admin_service_auth_dependency()`, the exact dependency every
  `/api/v1/internal/*` route in the repo uses.
- `responses/`, `config/` (`BaseServiceSettings`), `database/` (`Database`, `build_base(schema)`),
  `app_factory.py`, `health.py` — the standard scaffold every service is built from.
- **Confirmed absent**: any push/device-token/provider-abstraction code anywhere in shared-lib.

**RabbitMQ topology** — confirmed the exchange already supports the exact fan-out notification-service
needs with **zero publisher-side changes**: `automation.matched` is independently bound by three separate
consumer queues today (instagram-service, usage-service, analytics-service) on the same topic exchange,
same routing key, no coordination. A new notification-service queue binding to `sendlo.events` with its
own routing-key set is proven-safe by precedent, not a new pattern.

**Existing worker/consumer census** (18 containers total; full table with queue names and routing keys is
preserved in the audit transcript) — every one follows one identical shape: `RabbitMQClient.connect()` →
`declare_dead_letter_queue()` → `EventConsumer.consume(queue_name, routing_keys, handler,
queue_arguments=dead_letter_queue_arguments(...))` → run forever, heartbeat file touched every 15s
(`sendlo_shared.health.run_heartbeat`). notification-service's own workers follow this exact template.

**admin-service RBAC/audit machinery** (reused, not rebuilt):
- Permission-seeding migration pattern: module-level `PERMISSION_CODES`/`ROLE_PERMISSIONS` dicts +
  `op.bulk_insert`, exact template in `admin-service/alembic/versions/e6a2c9f3d817_control_plane_
  permissions.py` (the "add new codes to an existing system" shape, as opposed to the init migration's
  "seed everything from scratch" shape).
- `RbacService.get_effective_permissions()` special-cases SUPER_ADMIN as implicit-all.
- `AuditLogRepository.record()` commits immediately (survives a later rollback), payload convention:
  `action_id`, `service`, `requested`/`requested_changes`, `after`, `success`, `error` — the exact shape
  every new notification-admin mutation should follow.
- `ServiceClient` (admin-service's downstream-HTTP-client base) — a `NotificationServiceClient` is a
  straight copy of `PaymentServiceClient`'s shape.

### 1.2 Full domain-event catalog relevant to notification triggers

Read in full from `shared-lib/sendlo_shared/event_bus/events.py`. Grouped by category, with **consumer
status** (does anything act on it today, or would notification-service be the first real consumer):

| Category | Event | Fields (notification-relevant) | Consumed today by | Notification-service would be |
|---|---|---|---|---|
| Auth | `UserRegisteredEvent` (`user.registered`) | `user_id, email, phone` | nothing (docstring: "not consumed by anything yet") | first consumer — welcome email |
| Auth | `AuthSecurityEvent` (`auth.security_event`) | `user_id, action` (enum), `ip_address` | nothing | first consumer — supplementary to auth-service's own sync notice, or could fully replace it later (not decided here) |
| Instagram | `InstagramAccountConnectedEvent` (`instagram_account.connected`) | `user_id, instagram_account_id, username` | cache-rebuild consumers only | first human-facing consumer |
| Instagram | `InstagramStatusChangedEvent` (`instagram_status.changed`) | `user_id, connected: bool, token_expired: bool` | cache-rebuild consumers only | first human-facing consumer — "reconnect" notification on `connected=False` |
| Automation | `WorkflowStepFailedEvent` (`workflow_step.failed`) | `user_id, automation_id, workflow_id, error_message, attempts, will_retry` | analytics-service (raw storage/metrics only) | first human-facing consumer |
| Automation | `WorkflowCompletedEvent` (`workflow.completed`) | `status: COMPLETED\|FAILED\|SKIPPED, user_id` (via join) | analytics-service only | first human-facing consumer on `status=FAILED` |
| Billing | `PaymentSucceededEvent`, `PaymentFailedEvent`, `PaymentRefundedEvent`, `PaymentDisputeCreatedEvent` | full billing-fact fields | analytics-service raw storage only | first human-facing consumer |
| Billing | `SubscriptionCreatedEvent`, `SubscriptionActivatedEvent`, `SubscriptionRenewedEvent`, `SubscriptionCancelledEvent`, `SubscriptionExpiredEvent`, `TrialStartedEvent`, `TrialEndedEvent` | billing-fact snapshot + status | analytics-service raw storage, auth/automation cache consumers (for `EntitlementChangedEvent` only, not these) | first human-facing consumer |
| System | `FreePlanChangedEvent` (`plan.free_changed`) | `plan_id, limits, features`, no `user_id` | analytics-service, cache consumers | platform-wide, not per-user — likely out of scope for direct notification (see §17) |

**Confirmed gaps — no event exists for these product-language triggers named in the original spec catalog
(H7), and they must be newly designed, not "wired up":**
- **"Subscription expiring soon" / "past due" warning** — `SubscriptionExpiredEvent` only fires *after*
  Razorpay gives up; there is no proactive N-days-before warning anywhere.
- **"Instagram token expiring soon"** — `token_refresh_worker.py` either silently refreshes or disconnects
  outright (`InstagramStatusChangedEvent(connected=False)`); there is no advance-warning signal.
- **"Usage threshold reached" (e.g. 80% of monthly limit)** — usage-service publishes zero events of its
  own today (confirmed: no `EventPublisher` instance exists in usage-service at all). No threshold-crossing
  detection code exists anywhere.
- **"Workflow paused" / "workflow limit-reached"** — no such workflow state was found in
  instagram-service's `workflow_engine.py`; these are product-language aspirations from the original spec
  catalog, not confirmed real states. Flagged as an open question in §17, not designed as if real.

**Design consequence**: the three confirmed "-soon" warnings (subscription expiring, token expiring,
usage threshold) cannot be built as pure RabbitMQ event consumers — they require notification-service to
run its own scheduled poller calling the owning services' *existing* internal read APIs (payment-service's
`GET /internal/subscriptions` fields `current_period_end`/`trial_end`, usage-service's `GET
/internal/usage/{user_id}`, instagram-service's account data). This requires **zero changes to any other
service's publish side or schema** — consistent with the already-approved constraint that
notification-service "consumes, does not replace, existing domain events... no other service's publish
side changes" (Part G3).

---

## 4. Proposed notification-service architecture

```
                    sendlo.events (existing topic exchange, zero publisher changes)
                                        │
                    ┌───────────────────┴────────────────────┐
                    ▼                                         ▼
        notification-event-consumer                notification-scheduled-poller
        (binds new queue, fixed routing-key         (new worker; polls payment-service/
         allowlist — see §7)                          usage-service/instagram-service's
                    │                                  EXISTING internal read APIs for the
                    ▼                                  3 confirmed "-soon" gaps above)
              Rule Engine
    (notification_rules: event/check → notification_key → channels[])
                    │
                    ▼
      Creates PENDING rows in notification_deliveries
      (one row per recipient × channel — the durable,
       DB-level idempotent "outbox", not a second queue)
                    │
                    ▼
         notification-dispatch-worker
       (DB-polling sweep, same shape as subscription_worker/
        workflow_worker — picks up PENDING/retryable-FAILED
        rows, renders via TemplateRenderer, calls the
        channel's ProviderRegistry, updates delivery status)
                    │
        ┌───────────┼────────────────┬─────────────────┐
        ▼           ▼                ▼                 ▼
     Email        Push            In-App             SMS
   (SmtpEmail-   (Apns/Android-  (direct DB write   (Msg91Sms-
    Provider)     Push/WebPush    to in_app_         Provider —
                  behind one      notifications;     built for
                  PushProvider    unread-count +     completeness,
                  interface)      mark-read API)      unused at
                                                       launch, see §17)
        └───────────┴────────────────┴─────────────────┘
                              │
                              ▼
              notification_deliveries row updated
           (SENT/DELIVERED/FAILED, attempts, next_retry_at,
            provider_message_id — never secret values)

  Manual sends (Super Admin composer, H2) enter the SAME pipeline
  at "Creates PENDING rows" — resolved segment × channels → delivery
  rows → same dispatch worker. No parallel send path.

  OTP/security (H4): auth-service calls notification-service's
  POST /internal/render-and-send SYNCHRONOUSLY (no queue hop) —
  the one deliberate exception. Still writes a delivery row for a
  unified log, just inline instead of deferred to the poller.
```

**Ownership boundary**: new Postgres schema `notification`, new container(s), own Alembic history, own
`.env`. No other service's database is touched. notification-service calls other services' *existing*
internal read APIs (read-only) for the scheduled-poller checks; it never writes to another service's DB.
It publishes zero new domain events — nothing downstream reacts to a notification being sent (deliberate;
keeps the dependency graph one-directional).

---

## 5. Database / schema design (Postgres schema `notification`)

All tables use the standard `UUIDPrimaryKeyMixin`/`TimestampMixin` (`id`, `created_at`, `updated_at`) from
`sendlo_shared.models.base` unless noted. All FKs are **within this schema only** — exactly like every
other service, no cross-schema FKs; `user_id`/`admin_user_id` are plain UUID columns, application-level
references only.

### `notification_templates`
One row per **(notification_key, channel)** pair — e.g. `workflow_failed`/`EMAIL` and `workflow_failed`/
`PUSH` are two separate rows, since content shape genuinely differs per channel. This is deliberately NOT
one row per notification_key with a channel list, because version history/publish state must be
independently manageable per channel (an admin might fix the email copy without touching the push copy).

| Column | Type | Notes |
|---|---|---|
| `notification_key` | `text` | e.g. `workflow_failed`, `subscription_expiring_soon`, `otp_verification` |
| `channel` | enum `EMAIL\|PUSH\|IN_APP\|SMS` | |
| `name` | `text` | human label for the admin UI |
| `category` | enum `AUTHENTICATION\|ONBOARDING\|AUTOMATION\|BILLING\|PRODUCT\|SECURITY\|SYSTEM` | matches H7's catalog |
| `preference_tier` | enum `MANDATORY\|OPTIONAL\|MARKETING` | H8 — drives preference enforcement |
| `is_system` | `bool` | true for OTP/security-critical templates — content editable, template row itself cannot be deleted or have its tier downgraded below MANDATORY |
| `active_version_id` | `uuid`, FK → `notification_template_versions.id`, nullable | the currently-published version; NULL = no published version yet, template inert |
| unique | `(notification_key, channel)` | |

### `notification_template_versions`
| Column | Type | Notes |
|---|---|---|
| `template_id` | FK → `notification_templates.id` | |
| `version_number` | `int` | monotonic per template, starts at 1 |
| `status` | enum `DRAFT\|PUBLISHED\|ARCHIVED` | at most one `PUBLISHED` per template (enforced in service logic, not a DB constraint — matches `Plan`'s existing no-optimistic-locking convention) |
| `content` | `jsonb` | shape varies by channel — see §11 |
| `variables_used` | `jsonb` (list of strings) | computed at save time from `content`, for the admin UI's "this template references: {{user_name}}, {{plan_name}}" display |
| `created_by` | `uuid` (admin_user_id) | |
| `published_at` | `timestamptz`, nullable | |
| unique | `(template_id, version_number)` | |

**Rollback** = publish an *old* version's content as a **new** version (new `version_number`, `content`
copied from the target). History is never mutated or deleted — matches every other model in this codebase
(e.g. `DeletionOperation`, audit log) treating history as append-only.

### `notification_rules`
| Column | Type | Notes |
|---|---|---|
| `notification_key` | `text` | groups the template rows this rule fires |
| `trigger_type` | enum `EVENT\|SCHEDULED_CHECK` | |
| `trigger_source` | `text` | event_name (e.g. `subscription.expired`) for `EVENT`; a fixed check identifier (e.g. `subscription_expiring_soon`, `usage_threshold_reached`, `instagram_token_expiring_soon`) for `SCHEDULED_CHECK` |
| `condition` | `jsonb`, nullable | e.g. `{"days_before": 7}` for expiry warnings, `{"threshold_pct": 80}` for usage — interpreted by the specific trigger's handler code, not a generic rule-condition evaluator (no rule DSL/eval surface) |
| `channels` | `jsonb` (list of channel enums) | which `notification_templates` rows (via `notification_key` + each channel) this rule fires |
| `enabled` | `bool`, default `true` | |
| `updated_by` | `uuid` (admin_user_id), nullable | |

### `notification_deliveries` — the delivery log AND the durable outbox (one table, not two)
| Column | Type | Notes |
|---|---|---|
| `notification_key` | `text` | |
| `channel` | enum | |
| `recipient_user_id` | `uuid`, nullable | end-user recipient |
| `recipient_admin_user_id` | `uuid`, nullable | for test-sends to an admin's own account |
| `template_version_id` | FK, nullable | which version was actually rendered (NULL only for the rare ad-hoc-content manual send, H2) |
| `campaign_id` | FK → `notification_campaigns.id`, nullable | set for manual sends |
| `triggering_event_id` | `text`, nullable | the source domain event's own `event_id`, for correlation + idempotency |
| `correlation_id` | `text`, nullable | propagated per H6's cross-service correlation-id convention |
| `status` | enum `PENDING\|SENDING\|SENT\|DELIVERED\|FAILED\|BOUNCED\|SUPPRESSED` | `SUPPRESSED` = preference/opt-out blocked it, recorded not silently dropped |
| `provider` | `text` | e.g. `smtp`, `apns`, `fcm`, `webpush`, `msg91` |
| `provider_message_id` | `text`, nullable | |
| `attempts` | `int`, default 0 | |
| `next_retry_at` | `timestamptz`, nullable | dispatch-worker's poll predicate |
| `last_error` | `text`, nullable | passed through `AuditRedactor`-equivalent scrubbing before storage — never a raw provider error blob that might echo a token |
| `scheduled_for` | `timestamptz`, nullable | for scheduled campaigns |
| `sent_at` / `delivered_at` / `failed_at` | `timestamptz`, nullable | |
| unique (partial) | `(triggering_event_id, notification_key, channel, recipient_user_id) WHERE triggering_event_id IS NOT NULL` | DB-level idempotency, defense-in-depth beyond the Redis event lock |
| unique (partial) | `(campaign_id, channel, recipient_user_id) WHERE campaign_id IS NOT NULL` | one delivery per recipient per channel per campaign |
| index | `(status, next_retry_at)` | dispatch-worker's sweep query |
| index | `(recipient_user_id, created_at)` | admin "user's notification history" + creator's in-app list |

**Never stores**: OTP codes, password reset tokens, or any secret — OTP stays entirely in auth-service's
Redis-backed `OtpService` per H4; notification-service only ever sees rendered OTP-template *content* for
the synchronous render-and-send call, and the delivery row for that call records status/metadata, never
the code value itself.

### `notification_campaigns` (H2 — manual Super Admin sends)
| Column | Type | Notes |
|---|---|---|
| `name` | `text` | |
| `created_by` | `uuid` (admin_user_id) | |
| `notification_key` | `text`, nullable | set if using a published template |
| `ad_hoc_content` | `jsonb`, nullable | set if not using a template — still rendered through `TemplateRenderer`, never raw HTML stored/executed |
| `segment_filter` | `jsonb` | resolved filter definition (plan slug, subscription status, IG-connected bool, created-date range, usage threshold — see §10) |
| `channels` | `jsonb` (list) | |
| `status` | enum `DRAFT\|SCHEDULED\|SENDING\|COMPLETED\|CANCELLED\|FAILED` | |
| `scheduled_for` | `timestamptz`, nullable | **this table doubles as the schedule queue** — a poller queries `WHERE status='SCHEDULED' AND scheduled_for <= now()`, same DB-polling shape as every other scheduled-sweep worker in the codebase (`subscription_worker`, `workflow_worker`); no separate `scheduled_sends` table, avoiding two sources of truth for one concept |
| `audience_estimate` | `int`, nullable | snapshot at estimate-time, may drift from actual send-time count (documented, not silently hidden) |
| `idempotency_key` | `text`, unique | client-supplied, prevents duplicate campaign creation on a retried `POST` |
| `cancelled_at` | `timestamptz`, nullable | |

Sent/delivered/failed counts are **computed on read** via aggregate query against `notification_deliveries
WHERE campaign_id = ...` — never a separately-maintained counter column, avoiding dual-write drift (matches
H2's explicit "an aggregate rollup ... not a separate source of truth").

### `notification_preferences`
| Column | Type | Notes |
|---|---|---|
| `user_id` | `uuid`, unique | |
| `marketing_opt_in` | `bool`, default `false` | explicit opt-in default — see §17 for the legal/compliance confirmation this needs |
| `optional_channels` | `jsonb` | e.g. `{"email": true, "push": true, "in_app": true}` — per-channel toggle for OPTIONAL-tier only |

MANDATORY-tier notifications are never subject to this table — enforced in the dispatch worker
unconditionally, not by a row that could be misconfigured to block them.

### `device_tokens` (push)
| Column | Type | Notes |
|---|---|---|
| `user_id` | `uuid` | |
| `platform` | enum `IOS\|ANDROID\|WEB` | |
| `device_id` | `text` | client-generated stable id, for upsert-on-re-register |
| `credential` | `jsonb` | bare token string for iOS/Android; `{endpoint, keys: {p256dh, auth}}` Web Push subscription object for Web |
| `is_valid` | `bool`, default `true` | flipped `false` on provider rejection (invalid/expired token), never hard-deleted (auditability) |
| `last_used_at` | `timestamptz`, nullable | |
| unique | `(user_id, device_id)` | re-registering the same device updates in place |

### `in_app_notifications`
| Column | Type | Notes |
|---|---|---|
| `user_id` | `uuid` | |
| `notification_key` | `text` | |
| `delivery_id` | FK → `notification_deliveries.id` | correlation back to the unified log |
| `title` / `body` | `text` | |
| `icon_url` / `action_url` | `text`, nullable | |
| `is_read` | `bool`, default `false` | |
| `read_at` | `timestamptz`, nullable | |
| index | `(user_id, is_read, created_at)` | unread-count + list queries |

**No separate notification-service audit-log table.** Every admin-facing mutation reaches
notification-service exclusively through admin-service's proxy layer, which already owns auditing
(`admin.admin_audit_log`) for every other resource in this codebase — replicating that table inside
notification-service would create two audit trails for the same actions. This matches the established
convention exactly (payment-service, usage-service, automation-service all have zero audit tables of their
own).

---

## 6. API design

### 6a. Internal API (`/api/v1/internal/*`, `ADMIN_SERVICE_CREDENTIAL`-gated, called only by admin-service
unless noted)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/templates` | list, filter `category`/`channel`/`notification_key` |
| `GET` | `/templates/{id}` | |
| `POST` | `/templates` | create a new `(notification_key, channel)` row |
| `GET` | `/templates/{id}/versions` | version history |
| `POST` | `/templates/{id}/versions` | create a `DRAFT` version |
| `POST` | `/templates/{id}/versions/{version_id}/publish` | flips `status`, sets `active_version_id` |
| `POST` | `/templates/{id}/versions/{version_id}/rollback` | creates a **new** version copying that one's content, publishes it |
| `POST` | `/templates/{id}/preview` | renders `active_version` (or a given draft) against sample/admin-supplied variables, no send |
| `POST` | `/templates/{id}/test-send` | renders + sends to the calling admin's own email/device/in-app inbox only |
| `GET` | `/rules` / `GET /rules/{id}` | |
| `POST` | `/rules` / `PATCH /rules/{id}` | create/enable/disable/retarget |
| `GET` | `/campaigns` | paginated, filter `status` |
| `GET` | `/campaigns/{id}` | includes computed delivery-count rollup |
| `POST` | `/campaigns` | create `DRAFT`, idempotency-key required |
| `POST` | `/campaigns/{id}/estimate` | resolves `segment_filter` → per-channel audience count, read-only |
| `POST` | `/campaigns/{id}/send` | immediate or (if `scheduled_for` set) transitions to `SCHEDULED` |
| `POST` | `/campaigns/{id}/cancel` | only valid while `SCHEDULED` |
| `GET` | `/campaigns/{id}/deliveries` | paginated delivery log for that campaign |
| `GET` | `/deliveries` | paginated, filter `user_id`/`status`/`channel`/`notification_key`/date range — the admin "delivery analytics and failures" view |
| `GET` | `/deliveries/{id}` | |
| `POST` | `/deliveries/{id}/retry` | resets to `PENDING`, clears `next_retry_at`, increments a manual-retry marker distinct from automatic `attempts` |
| `GET` | `/users/{user_id}/preferences` | admin support-visibility, read-only |
| `GET` | `/users/{user_id}/device-tokens` | admin support-visibility — platform/validity/last-used only, **never the raw token value** |
| `DELETE` | `/users/{user_id}/purge` | new required step in the existing hard-delete saga (see §15) |
| `POST` | `/render-and-send` | **synchronous** (H4) — called directly by auth-service for OTP/security templates, bypasses the rules engine entirely; request body: `{notification_key, channel, recipient: {email or phone or user_id}, variables}`; returns success/failure inline |

### 6b. Creator-facing API (`/api/v1/notifications/*`, JWT-gated via
`sendlo_shared.security.build_current_user_id_dependency`, nginx-exposed following usage-service's `/api/v1/
usage` pattern exactly)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/notifications` | paginated in-app list for the current user |
| `GET` | `/notifications/unread-count` | |
| `POST` | `/notifications/{id}/read` | |
| `POST` | `/notifications/read-all` | |
| `GET` | `/notifications/preferences` | |
| `PATCH` | `/notifications/preferences` | cannot touch MANDATORY-tier behavior — there is nothing to toggle for it |
| `POST` | `/notifications/device-tokens` | register/upsert |
| `DELETE` | `/notifications/device-tokens/{id}` | e.g. on logout |

### 6c. admin-service proxy layer (`/api/v1/admin/notifications/*`)

Thin 1:1 proxies of every §6a route (except `/render-and-send`, which is service-to-service only, never
admin-facing), each wrapped in the standard audit pattern (`NotificationAdminService`, mirroring
`EntitlementOverrideAdminService`'s success/failure-both-recorded shape) and gated by the new permission
codes (§9). `POST /campaigns/{id}/send` additionally enforces H2's confirmation-threshold rule
server-side (not just a frontend confirm dialog) — if `audience_estimate` exceeds the configured
threshold, the route requires an explicit `confirmed: true` field in the request body, returning `409`
without it.

---

## 7. Event / queue design

**New RabbitMQ artifacts**, all following the existing `EventConsumer`/`RabbitMQClient` pattern verbatim:

- Exchange: reuses existing `sendlo.events` (topic). **No new exchange.**
- Queue `notification_events`, bound with a **fixed routing-key allowlist** (static at startup, matching
  every other consumer's pattern — RabbitMQ topic bindings aren't dynamically re-bound per DB-row rule
  change; the `notification_rules` table's `enabled` flag is the actual per-rule on/off switch, checked
  after the event is received, not at the binding level):
  `user.registered`, `auth.security_event`, `instagram_account.connected`, `instagram_status.changed`,
  `workflow_step.failed`, `workflow.completed`, `payment.succeeded`, `payment.failed`, `payment.refunded`,
  `payment.dispute_created`, `subscription.created`, `subscription.activated`, `subscription.renewed`,
  `subscription.cancelled`, `subscription.expired`, `trial.started`, `trial.ended`.
- DLQ: `notification_events.dlq` bound to `sendlo.dlx`, declared via `declare_dead_letter_queue()` —
  standard.
- Worker `notification-event-consumer`: for each received event, looks up `notification_rules WHERE
  trigger_type='EVENT' AND trigger_source=event.event_name AND enabled=true`; for each matched rule × each
  channel in `rule.channels`, checks `notification_preferences` (skip with `status=SUPPRESSED` if
  opted-out and tier is OPTIONAL/MARKETING; never skip MANDATORY), then inserts a `PENDING`
  `notification_deliveries` row (idempotent via the partial unique constraint — a duplicate insert on
  redelivery is a safe no-op, not an error, matching `UsageLedgerRepository.record_if_not_duplicate`'s
  existing idempotency idiom).
- Worker `notification-scheduled-poller`: runs on an interval (proposed 15 minutes, configurable),
  executes each `SCHEDULED_CHECK`-type rule's specific handler (three concrete handlers at launch:
  subscription-expiring-soon via payment-service's internal read API, usage-threshold via usage-service's,
  IG-token-expiring-soon via instagram-service's — **new read-only internal API additions needed in those
  three services**, see §17), creates `PENDING` delivery rows the same way, idempotent per-day via the
  same unique constraint (`triggering_event_id` set to a synthetic deterministic id like
  `{check_name}:{entity_id}:{date}` so re-running the poller within the same day doesn't duplicate-send).
- Worker `notification-dispatch-worker`: DB-polling sweep (same shape as `subscription_worker`) over
  `notification_deliveries WHERE status IN ('PENDING','FAILED') AND (next_retry_at IS NULL OR
  next_retry_at <= now())`, renders via `TemplateRenderer`, calls the channel's provider, updates status +
  `attempts`/`next_retry_at`/`last_error` (see §13 for backoff schedule).
- Campaign sends (H2) and OTP sync sends (H4) both feed the same `notification_deliveries` table — the
  dispatch worker (for campaigns) or an inline call (for OTP) is the only thing that ever talks to a
  provider. **One delivery pipeline, three entry points** (event-triggered, scheduled-check-triggered,
  manual/campaign-triggered), consistent with the standing rule that every channel/trigger shares one
  pipeline.

---

## 8. Provider abstraction

Per D6b (already approved) — one `Protocol` per channel type, zero Firebase-specific (or any
provider-specific) types anywhere outside that channel's one concrete implementation file.

```python
class EmailProvider(Protocol):
    async def send(self, *, to: str, subject: str, html_body: str, text_body: str) -> ProviderResult: ...

class PushProvider(Protocol):
    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult: ...

class SmsProvider(Protocol):
    async def send(self, *, phone: str, body: str) -> ProviderResult: ...

class ProviderResult(BaseModel):
    success: bool
    provider_message_id: str | None
    error: str | None
    retryable: bool  # distinguishes "bad token, don't retry" from "transient 5xx, retry"
```

**Concrete implementations**:
- `SmtpEmailProvider` — `aiosmtplib`, same library auth-service already uses; own `SMTP_*` env vars in
  notification-service's own `.env` (duplicated config, not shared across service boundaries — matches
  every other cross-service credential today, e.g. each service has its own copy of
  `ADMIN_SERVICE_CREDENTIAL`).
- `ApnsProvider` — direct HTTP/2 token-based auth to Apple (`APNS_KEY_ID`, `APNS_TEAM_ID`,
  `APNS_AUTH_KEY_PATH` or `APNS_AUTH_KEY_CONTENT`, `APNS_BUNDLE_ID`, `APNS_USE_SANDBOX`). No FCM
  intermediary for iOS.
- `AndroidPushProvider` — FCM HTTP v1 API (the only production-viable Android transport, per D6b's own
  reasoning), config `FCM_PROJECT_ID`, `FCM_SERVICE_ACCOUNT_JSON`. This is the **only** file in the entire
  codebase allowed to import anything Firebase-specific — the registry/pipeline/delivery-log/retry logic
  never see an FCM type.
- `WebPushProvider` — Web Push protocol + VAPID (`VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`,
  `VAPID_SUBJECT` = a contact mailto: URL, required by the spec). No proprietary gateway.
- `Msg91SmsProvider` — reuses the exact pattern auth-service's `SmsSender` already proves works; own
  `MSG91_*` env vars. Built for completeness/future extensibility; **not wired to any rule at launch** (see
  §17 — no confirmed SMS notification category beyond OTP, which stays in auth-service per H4).
- `InAppProvider` — not an external provider; a direct write to `in_app_notifications`, modeled behind the
  same interface shape purely for pipeline uniformity (one dispatch-worker code path handles all four
  channels identically: render → call provider.send() → record result).

**Registry**: `PROVIDER_REGISTRY: dict[Channel, Provider]`, populated at startup from
`get_settings()`-driven env vars — a future alternate provider (e.g. a different Android transport) is a
new class + one registry-line change, never a pipeline change.

**No credentials in the database, ever** — every credential above is environment/secrets-sourced only,
identical to `RAZORPAY_KEY_SECRET`/`SMTP_PASSWORD`/every existing `*_SECRET` in the repo. There is
deliberately no `notification_provider_credentials` table.

**Credential availability**: per D6b, APNs/FCM/VAPID credentials are **not yet available**. The full
abstraction, device-token lifecycle, and unit/integration tests (mocked provider HTTP responses) are built
and tested regardless. **Real end-to-end delivery against live Apple/FCM/Web-Push endpoints is explicitly
blocked until credentials are supplied** — this must be stated in every implementation-phase report
touching push, never silently marked "done."

---

## 9. RBAC permissions

Three new permission codes, seeded via a new admin-service migration following the exact
`e6a2c9f3d817`-style "add codes to an existing system" template (module-level `PERMISSION_CODES`/
`ROLE_PERMISSIONS` dicts, `op.bulk_insert` looking up existing role ids by name):

| Code | Description | Grants |
|---|---|---|
| `notifications.read` | View templates, rules, campaigns, deliveries, preferences | ADMIN, SUPPORT, FINANCE, OPERATIONS — same read-tier set as `automations.read`/`instagram.read`/`usage.read` |
| `notifications.write` | Create/edit templates + versions, publish/rollback, create/edit rules, create/edit campaign drafts, preview, test-send | ADMIN only |
| `notifications.send` | Actually dispatch (send-now or schedule) a manual campaign to real recipients | **zero explicit grants** — SUPER_ADMIN-only via implicit-all, same irreversible-action pattern as `users.hard_delete`/`subscriptions.hard_delete` |

`notifications.read`/`notifications.write` split from `notifications.send` per H3's explicit reasoning: an
ADMIN can build and preview templates/campaigns without being trusted to blast the live user base.

---

## 10. Admin Panel requirements (backend API contract — no frontend exists in this repo)

Per G4's nav IA, the "Notifications" section needs these screens, each backed entirely by §6c's routes:

- **Overview**: recent campaign activity, delivery success-rate trend (from `GET /deliveries` aggregated
  client-side or a future dedicated summary route — not designed here as a separate endpoint since it's a
  straightforward aggregate over already-exposed data; add one if the frontend proves it's needed).
- **Email Templates / Push Templates / In-App**: per-channel template list + editor (block-based, §11),
  version history, publish/rollback, preview, test-send.
- **Rules**: list/create/enable-disable, event-or-scheduled-check trigger picker, channel selection.
- **Composer (manual send, H2)**: recipient targeting (single user / explicit id list / segment filter —
  reusing the Users list's existing filter vocabulary: plan slug, subscription status, active/suspended,
  Instagram-connected, created-date range, usage threshold, extended with a payment-service join for
  plan/subscription filters), channel selection, template-or-ad-hoc content, preview (desktop/mobile
  email, push, in-app), mandatory test-send-to-self before any real send, audience estimate, schedule-or-
  send-now, confirmation gate above the configurable threshold.
- **Delivery Logs**: filterable list (`GET /deliveries`), per-row detail, individual retry action.
- **Preferences**: read-only view of a given user's preference state (support-diagnostic use case — "why
  didn't this user get their email").

Every screen maps 1:1 to an already-designed route in §6; no navigation item here lacks a backend contract.

---

## 11. Email template system design

**Content shape** (`notification_template_versions.content` JSONB, for `channel='EMAIL'`):

```json
{
  "subject": "Your {{plan_name}} subscription is expiring soon",
  "preheader": "Renew now to avoid losing access",
  "blocks": [
    {"type": "logo", "src": "{{brand_logo_url}}"},
    {"type": "heading", "text": "Hi {{user_name}}, your plan expires {{expiry_date}}"},
    {"type": "text", "text": "..."},
    {"type": "button", "label": "Renew now", "url": "{{renewal_url}}"},
    {"type": "divider"},
    {"type": "footer"}
  ]
}
```

**Block palette** (per H7): Text, Heading, Image, Logo, Button, Divider, Spacer, Social links, Footer, OTP
code, Plan card, Invoice summary, Security warning, Feature list, Dynamic table. Each block type is a
fixed, allowlisted structure — **never raw HTML stored or rendered**. Rendering walks the `blocks` array
server-side and produces final HTML from a fixed set of block-to-HTML-fragment functions; variable
substitution within any text field uses `sendlo_shared.templates.TemplateRenderer` exactly as-is (same
dumb `{{key}}` regex, same "no code execution surface" property already proven safe for DM templates).

**Variables**: each `notification_key` has a fixed allowlist of variables it's permitted to reference
(e.g. `workflow_failed` → `{{user_name}}, {{automation_name}}, {{error_message}}, {{dashboard_url}}`),
defined in code (mirroring `WORKFLOW_SUPPORTED_VARIABLES`'s exact pattern) — not admin-editable, so a
template can never reference a variable that doesn't exist for that trigger. Saving a version validates
every `{{...}}` token against the allowlist and rejects unknown ones (`422`), rather than silently leaving
them unrendered in production.

**Versioning/publish/rollback**: exactly as described in §5 — `DRAFT → PUBLISHED`, at most one
`PUBLISHED` per `(notification_key, channel)`, rollback = new version copying old content, publish it.
History never mutated.

**Preview**: `POST /templates/{id}/preview` renders the given (or active) version against either
admin-supplied sample variables or a real user's actual data (admin-selected, for realistic preview) —
read-only, no send, no delivery row created.

**Push and In-App content shapes** (same versioning/publish machinery, different `content` schema):
```json
// PUSH
{"title": "Workflow failed", "body": "{{automation_name}} stopped: {{error_message}}", "deep_link": "sendlo://automations/{{automation_id}}", "image_url": null}
// IN_APP
{"title": "Workflow failed", "body": "{{automation_name}} stopped: {{error_message}}", "icon": "warning", "action_url": "/automations/{{automation_id}}"}
// SMS (built, unused at launch per §17)
{"body": "Sendlo: {{automation_name}} stopped. Check your dashboard."}
```

---

## 12. Push architecture

Per D6b/§8. Device-token lifecycle:
- **Registration**: creator app calls `POST /notifications/device-tokens` with `{platform, device_id,
  credential}` on login/app-open; upserted via the `(user_id, device_id)` unique constraint.
- **Refresh**: same endpoint, same upsert — a rotated token just overwrites `credential` for that
  `device_id`.
- **Multi-device**: no uniqueness constraint on `credential` itself or a single-device-per-user limit — a
  user can have N valid device rows.
- **Invalid-token pruning**: `ApnsProvider`/`AndroidPushProvider`/`WebPushProvider` all return
  `ProviderResult(success=False, retryable=False)` on a provider-confirmed invalid/unregistered/expired
  token (APNs `BadDeviceToken`/`Unregistered`, FCM `UNREGISTERED`, Web Push `410 Gone`); the dispatch
  worker, on receiving `retryable=False` from a push provider specifically, sets that `device_tokens`
  row's `is_valid=false` (not deleted — retained for audit/debugging) in the same transaction as the
  delivery-row update.
- **Removal on logout**: `DELETE /notifications/device-tokens/{id}`, called by the client on explicit
  logout.
- **Fan-out to multiple devices**: the rules-engine step (§7) creates one `notification_deliveries` row
  **per valid device**, not one row per user for the PUSH channel — so partial failure (one of three
  devices has a stale token) is independently tracked and retried.

---

## 13. Retry / idempotency / DLQ strategy

**Event-consumption layer** (RabbitMQ, unchanged from existing infra): Redis idempotency lock
(`EventConsumer`, 7-day TTL, per-queue-scoped) prevents double-processing the same event by
`notification-event-consumer`. On handler exception, the lock releases (so a DLQ replay or redelivery can
retry) and the message nacks-without-requeue into `notification_events.dlq` if the queue was declared with
DLQ arguments — standard, no new mechanism.

**Delivery-dispatch layer** (new, DB-row-based — the actual "did the email/push/SMS go out" retry logic):
- `notification_deliveries.attempts`/`next_retry_at`/`status` drive an exponential-backoff sweep:
  attempt 1 immediate, attempt 2 after 1 minute, attempt 3 after 5 minutes, attempt 4 after 30 minutes,
  attempt 5 (final) after 2 hours — then `status='FAILED'` permanently, surfaced in the admin Delivery Logs
  view for manual retry (`POST /deliveries/{id}/retry`, which resets `attempts=0`/`next_retry_at=NULL`).
  Exact backoff schedule is a config constant (`NOTIFICATION_RETRY_BACKOFF_SECONDS`), not hardcoded
  per-provider, so it's tunable without a code change.
- **Idempotency at the row level**: the two partial unique constraints in §5
  (`triggering_event_id`+`notification_key`+`channel`+`recipient_user_id`, and
  `campaign_id`+`channel`+`recipient_user_id`) guarantee a duplicate rule-match or duplicate scheduled-poll
  pass creates zero duplicate rows — an `INSERT ... ON CONFLICT DO NOTHING` idiom, matching
  `UsageLedgerRepository.record_if_not_duplicate`'s existing pattern exactly.
- **DLQ for the dispatch layer**: there is no RabbitMQ queue at this layer (it's DB-polling, not a
  consumer) — "dead lettering" here means `status='FAILED'` after exhausting the backoff schedule, visible
  and individually retryable via the admin API, which is the equivalent guarantee (nothing silently
  vanishes) without requiring a second message broker hop for what's fundamentally a database-state-machine
  problem.
- **Rate limiting**: the dispatch worker enforces a per-provider concurrent-send cap (config constant per
  provider, e.g. SMTP relay rate limits, FCM/APNs per-app rate limits) via a bounded semaphore — protects
  against a large campaign send tripping a provider's own rate limit and getting the whole account
  throttled. Campaign sends additionally batch (config constant, e.g. 500 recipients per batch) rather than
  enqueueing an unbounded number of rows in one transaction.
- **Provider failure isolation**: one provider being down (e.g. SMTP relay outage) only stalls EMAIL-channel
  rows (`next_retry_at` pushes them back into the future) — PUSH/IN_APP/SMS rows for the same event are
  unaffected, since each channel's delivery row is independent from the start.

---

## 14. Security considerations

- **No secrets ever stored or logged**: OTP codes/tokens never enter this service's tables (H4 — OTP
  delivery stays in auth-service's Redis-based flow; notification-service only renders OTP-template
  *content* for the synchronous call, never persists the code). `last_error` fields pass through a
  redaction step (denylist-based, same `AuditRedactor` concept as H6, applied here too) before storage, in
  case a provider error message ever echoes part of a payload.
- **Template injection**: the block-based content model + `TemplateRenderer`'s dumb-substitution renderer
  has no code-execution surface (confirmed already true for the existing DM-template use of this exact
  renderer) — there is no Jinja2, no `eval`, no server-side template language with control-flow.
- **IDOR**: every user-scoped route (`/notifications/*` creator-facing) resolves `user_id` from the JWT,
  never from a request parameter; every admin-facing `/users/{user_id}/*` route requires the caller to
  already hold `notifications.read`/`notifications.write` (no separate per-user ownership check needed
  since admin routes are inherently cross-user by design, same as every other admin-service resource).
- **Preference enforcement is a hard contract, not best-effort**: the dispatch worker checks
  `notification_preferences` before ever calling a provider for OPTIONAL/MARKETING tier — a bug that skips
  this check is a compliance issue, not a UX issue, so it's enforced in exactly one place (the dispatch
  worker's pre-send gate), not duplicated/re-implemented per channel.
- **Rate limiting on admin-triggered sends**: `test-send` and `preview` are rate-limited per admin_user_id
  (reuse `sendlo_shared`'s existing rate-limit primitive, same one already used for OTP requests) to
  prevent an admin account compromise from being used to spam externally via repeated test-sends.
- **Device-token exposure**: `GET /internal/users/{user_id}/device-tokens` (admin support view) never
  returns the raw `credential` value — platform, validity, last-used-at only.
- **Provider credentials**: environment/secrets only, per §8 — no credential ever appears in an API
  response, log line, or database row.
- **Segment-filter injection**: `segment_filter` JSONB is interpreted against a fixed, allowlisted set of
  filter keys (plan slug, subscription status, IG-connected, created-date range, usage threshold) mapped to
  parameterized queries — never string-concatenated into SQL, never an arbitrary-filter/SQL-injection
  surface.
- **Confirmation gate is server-enforced**, not just a frontend dialog (§6c) — a scripted/automated caller
  can't bypass the large-audience confirmation by skipping a UI step.

---

## 15. Migration / deployment plan

**Sequencing** (each step independently testable/deployable, matching this project's established
increment-by-increment discipline):

1. **Service scaffold**: `notification-service/` directory, `Dockerfile` (copy of an existing service's),
   `app/main.py` via `create_app()`, `app/core/config.py` extending `BaseServiceSettings`, `alembic/env.py`
   copied verbatim from auth-service's (only import paths change), first migration = `CREATE SCHEMA IF NOT
   EXISTS notification` + every table from §5. `docker-compose.yml`: one API block (`notification-service`,
   port 8000 internal, own `.env`) + three worker blocks (`notification-event-consumer`,
   `notification-scheduled-poller`, `notification-dispatch-worker`), all reusing the API block's Dockerfile
   with different `command:`, `x-service-defaults`/`x-worker-healthcheck` anchors — identical shape to
   every existing service+worker group. `nginx`: no location block needed for `/api/v1/internal/*` (never
   public, per repo convention); a new `upstream notification_service {...}` + `location /api/v1/
   notifications {...}` block IS needed for the creator-facing routes (§6b), following the `/api/v1/usage`
   pattern exactly.

   **Status 2026-08-18 — DONE.** Full scaffold built exactly as specified, with one deliberate refinement:
   `NotificationTemplate.active_version_id` was dropped in favor of a DB-enforced partial unique index on
   `notification_template_versions` (`ux_notification_template_versions_one_published`, one row per
   `template_id` `WHERE status='PUBLISHED'`) — avoids a circular FK between the two tables (the same class
   of problem this codebase already hit with `Automation.workflow_id`/`Workflow.automation_id`), and
   strengthens "at most one published version" from service-logic-only to DB-enforced. All seven tables
   from §5 created via migration `c8a1e5f3d942` (init); all seven SQLAlchemy models built with every index/
   constraint from §5, including both partial unique indexes on `notification_deliveries` (event-dedup,
   campaign-dedup) that back §13's idempotency design. `notification-event-consumer` binds `sendlo.events`
   on the exact 17-routing-key allowlist from §7 (handler logs receipt only — real rule-matching is Gate
   3); `notification-scheduled-poller` and `notification-dispatch-worker` are running DB-polling loops with
   no real check/dispatch logic yet (Gate 6 and Gate 2+ respectively) — `redis_client=None` on the event
   consumer, matching usage-service's own documented reasoning (several bound events, e.g.
   `workflow_step.failed`, already have other independent consumers racing for the same global Redis
   idempotency key; the DB-level partial unique index is this service's real idempotency guarantee).
   `docker-compose.yml` gained one API block + three worker blocks; `infra/nginx/conf.d/sendlo.conf` gained
   `upstream notification_service`, a public `/api/v1/notifications` location (creator-facing, no routes
   registered yet — reaches the service and 404s from FastAPI, proven live), and `/api/v1/internal/*`
   correctly has no location block (proven live — reaches nginx's own 404, never the container).
   `infra/postgres/init-schemas.sql` gained the `notification` schema line for future fresh-volume
   deployments (this dev environment's existing volume needed the schema created once by hand, same
   bootstrap step every prior service's first deployment implicitly relied on). Verified against the real
   dev stack: image built, migration applied, 17/17 new tests passed (model constraints — unique-key-
   channel, one-published-version, both delivery-dedup partial indexes, campaign idempotency-key, device-
   token upsert-key, preference defaults — plus an app-boot health-check test), all four containers
   deployed healthy, nginx reloaded and live-verified via curl (health/docs 200, creator route reaches the
   service, internal route correctly unreachable from outside the network), and a real
   `WorkflowStepFailedEvent` published end-to-end proved the RabbitMQ fan-out works with zero publisher-
   side changes (the event-consumer's log shows the exact `event_id` published). Zero pre-existing
   services/containers were disturbed (confirmed via unchanged uptimes on everything except the four new
   containers).
2. **Rules engine + email channel only**: `notification_templates`/`notification_template_versions`/
   `notification_rules`/`notification_deliveries` tables, `notification-event-consumer` bound to the real
   event catalog (§7), `notification-dispatch-worker` with only `SmtpEmailProvider` wired, admin-service
   proxy routes for templates/rules/deliveries. Seed a first real template (e.g. `workflow_failed`/`EMAIL`)
   and verify end-to-end against the live dev stack: publish a `WorkflowStepFailedEvent`-triggering
   condition for real, confirm an email delivery row reaches `SENT` (or a safe dev-mode
   provider stub if no real SMTP relay is configured for this environment — confirm with you first).

   **Status 2026-08-18 — DONE, real Gmail SMTP relay used (not a stub).** Implemented exactly as
   specified, plus two genuine implementation-time discoveries not fully specified at the Gate-1 level of
   detail, both resolved and documented in code:

   - **Recipient resolution gap**: dispatching an email needs the recipient's actual address, but
     notification-service only ever has `user_id` — that data lives in auth-service. Every existing
     internal-to-internal call in this codebase is brokered through admin-service
     (`build_admin_service_auth_dependency`, which hardcodes the caller identity to `"admin-service"` and
     requires an acting-admin header), which is semantically wrong for an unattended, event-triggered
     lookup with no human admin involved. Added a new, distinct, purely additive shared-lib dependency —
     `sendlo_shared.security.build_service_auth_dependency` — a plain shared-credential check with none of
     the admin-specific requirements, reusing the existing `ADMIN_SERVICE_CREDENTIAL` value rather than
     introducing a second secret. auth-service gained one new route,
     `GET /internal/users/{id}/contact-info` (email + phone only, gated by the new dependency), called
     directly by notification-service — the first direct service-to-service call in this codebase that
     bypasses admin-service as broker, since this genuinely isn't an admin action. Zero existing routes or
     behavior modified.
   - **Variable-passing gap**: rendering happens at dispatch time (potentially minutes after the
     triggering event was consumed), but the event itself doesn't persist. Added an additive
     `notification_deliveries.variables` JSONB column (migration `f3a1c8e2b479`) — the rules engine
     snapshots the recipient-relevant event fields onto the delivery row at creation time; the dispatch
     worker renders the row's fixed `template_version_id` against these stored variables later, with no
     need to re-fetch the original event.

   Also refined at implementation time (schema unchanged, only the query used to enforce it strengthened):
   `NotificationTemplate.active_version_id` from the original Gate 1 write-up was never actually built —
   Gate 1 itself already replaced it with the DB-enforced partial unique index, and Gate 2's rules engine
   reads "the published version" via `get_published_for_template`, exactly as that decision intended.

   **Real bug found and fixed during Gate 2's own testing** (not present in Gate 1, since Gate 1 had no
   UPDATE paths): `NotificationRuleRepository.save()`, `NotificationTemplateVersionRepository.save()`, and
   `NotificationDeliveryRepository.save()` each did a bare `flush()` with no `refresh()` — since
   `updated_at` is DB-computed (`onupdate=func.now()`), a response schema reading it back immediately
   after an UPDATE (e.g. `PATCH /rules/{id}`) raised `MissingGreenlet`. Fixed by adding
   `session.refresh(...)` to all three, the exact same fix payment-service's `SubscriptionRepository.save()`
   already documents for the identical hazard. Caught by `test_internal_rules_api.py`'s own update-rule
   test, not found live — the value of running the full suite before deploying.

   **Implemented exactly per your instruction list**: template/version management (create/version/publish/
   rollback/preview/test-send), rules engine (event → rule match → preference-aware delivery-row creation),
   real event → rule → delivery pipeline (`RulesEngineService`, wired into
   `notification-event-consumer`'s real handler), SMTP email provider (`SmtpEmailProvider`, this service's
   own credential set — reuses auth-service's real dev Gmail relay value for now, per plan §17 open
   decision #1, still unresolved on whether to separate them), `TemplateRenderer`-based variable
   substitution with an escape-after-substitute block renderer (`app/services/email_renderer.py`),
   retry/backoff (5-attempt schedule: immediate/1min/5min/30min/2hr, `DeliveryDispatchService`), delivery
   status tracking + DB-level idempotency (the partial unique indexes from Gate 1, exercised for real by
   the rules engine's insert-and-catch-conflict idiom), admin-service proxy APIs for templates/rules/
   deliveries (audited on every mutation via `NotificationAdminService`, matching
   `EntitlementOverrideAdminService`'s exact pattern), `notifications.read`/`notifications.write` RBAC
   (`notifications.send` deliberately not added yet — no route needs it until manual campaigns, Gate 7),
   and the `workflow_failed`/EMAIL seed (migration `f3a1c8e2b479`, triggered by the real
   `workflow_step.failed` event — chosen over `workflow.completed` because `WorkflowStepFailedEvent`
   carries a real `error_message` field). OTP/security delivery in auth-service was not touched at all —
   confirmed via `git diff` that `app/services/otp_service.py`/`email_sender.py`/`sms_sender.py` have zero
   changes.

   **Verified against the real dev stack, end to end, using the real Gmail SMTP relay (not mocked, not
   stubbed)**: images rebuilt (all four notification-service-Dockerfile-sharing tags — a real mistake made
   and caught here: `docker compose build notification-service` alone does NOT rebuild the three sibling
   worker images, each gets its own separately-tagged image despite sharing a Dockerfile, same as
   usage-service's existing pattern; fixed by rebuilding all four and confirming via `docker inspect`'s
   image digest before re-testing), notification-service's migration applied, admin-service's new RBAC
   migration applied (`a2d6f9c1e835`), full suites re-run (notification-service 78 passed — new service,
   no prior baseline; auth-service 171 passed + 3 confirmed-flaky-in-full-suite/pass-in-isolation + 24
   pre-existing `localhost`-hardcoded errors, all unrelated to the two purely-additive files this phase
   touched; admin-service 153 passed, up from 148 by exactly the 5 new tests; shared-lib's new
   `build_service_auth_dependency` tests 10 passed). Live-verified with real inserted data and a real
   external SMTP provider: (1) published a genuine `WorkflowStepFailedEvent` for a real seeded auth-service
   user (real email address) — event received, rule matched, delivery row created with correctly-extracted
   variables, dispatch worker resolved the recipient via the new auth-service call, rendered the template,
   and sent a real email via Gmail SMTP, reaching `SENT` within one dispatch-poll cycle; (2) republished
   the identical event (same `event_id`) — confirmed `duplicate_skipped` logged and the DB still held
   exactly one delivery row, proving the DB-level idempotency guard live, not just in tests; (3) triggered
   a real permanent-failure classification by dispatching to a syntactically invalid address — Gmail's own
   SMTP server rejected it with a genuine `553 5.1.3` RFC-5321 error, correctly classified as
   `retryable=False` via the real `aiosmtplib.SMTPRecipientRefused` exception type (not simulated), delivery
   marked `FAILED` with no retry scheduled; (4) called `POST /deliveries/{id}/retry` against that real
   `FAILED` row through the live internal API — correctly reset to `PENDING`/`attempts=0`. Retryable
   (transient) SMTP failure classification and the full 5-attempt backoff schedule are proven by
   `test_delivery_dispatch_service.py`'s exhaustive state-machine tests (using the real retry logic against
   the real migrated schema, with a fake provider standing in only for the network call) rather than a live
   transient Gmail outage, which isn't something to safely or deterministically simulate against a real
   external provider — flagged explicitly rather than silently claimed as live-proven. All test data (2
   auth-service test users, delivery rows, stray test-created templates/rules) cleaned up afterward; the
   real `workflow_failed` seed template/rule were confirmed untouched. All 28 pre-existing containers
   confirmed undisturbed (unchanged uptimes) — only auth-service, admin-service, and the four
   notification-service-family containers were redeployed.

3. **In-app channel**: `in_app_notifications` table, creator-facing `/notifications/*` routes,
   `InAppProvider` wired into the dispatch worker.
4. **Preferences**: `notification_preferences` table + creator-facing preference routes + dispatch-worker
   enforcement gate.
5. **Push abstraction**: `device_tokens` table, device-token registration routes, the full `PushProvider`
   abstraction + all three concrete implementations, unit/integration tests with mocked provider HTTP
   responses. **Real E2E delivery blocked until you supply APNs/FCM/VAPID credentials** — built and tested
   short of that, explicitly flagged as incomplete for live delivery in the phase report.
6. **Scheduled-check pollers**: the three "-soon" warning handlers (§7) — requires adding one new read-only
   internal API method to each of payment-service, usage-service, instagram-service if the needed field
   isn't already exposed via an existing internal route (needs a quick per-service check before this step;
   payment-service's `GET /internal/subscriptions` likely already exposes `current_period_end`/`trial_end`
   per-row, usage-service's `GET /internal/usage/{user_id}` already exposes `used`/`limit`, so this may be
   zero new endpoints — confirmed during implementation, not assumed here).
7. **Manual campaigns (H2)**: `notification_campaigns` table, composer routes, segment-filter resolution
   (payment-service join for plan/subscription filters), confirmation-threshold enforcement, campaign
   scheduling poller.
8. **RBAC migration** in admin-service (§9) — can land any time before step 2's admin-proxy routes go live;
   sequenced explicitly here to land alongside step 2 so the permission codes exist before anything gates
   on them.
9. **User hard-delete saga integration**: add notification-service as a new step in the existing
   `UserDeletionService._SERVICE_ORDER` (admin-service) — `DELETE /internal/users/{user_id}/purge`
   deletes/anonymizes that user's `notification_deliveries`/`device_tokens`/`in_app_notifications`/
   `notification_preferences` rows. This is a **required addition to already-shipped Priority-1 code**,
   not new infrastructure — flagged explicitly since it's easy to forget once notification-service exists
   after the saga was built.
10. **OTP/security template centralization (H4)**: `POST /internal/render-and-send` route, auth-service's
    `OtpService`/`_notify_best_effort` updated to call it instead of `EmailSender`/`SmsSender` directly for
    *content rendering* — **delivery mechanism stays exactly as synchronous as today**, this step only
    centralizes template *content* ownership, deliberately sequenced last since it touches a
    security-critical, already-working path and should not be rushed ahead of the rest of the platform
    being proven stable.

Every step gets the same rigor already established in this project: rebuild, migrate, run full test suite,
redeploy, live-verify against the real dev stack (SQL + curl), before moving to the next.

---

## 16. Testing and E2E plan

- **Unit tests**: every provider implementation tested against mocked HTTP responses (success, transient
  failure/retryable, permanent failure/invalid-token) — no test ever calls a real Apple/Google/VAPID
  endpoint. `TemplateRenderer` reuse means its existing test coverage already proves the substitution
  primitive; new tests cover the block-to-HTML rendering and variable-allowlist validation specifically.
- **Rules-engine tests**: event → rule match → correct delivery rows created (right recipients, right
  channels, right template version), preference-suppression correctly produces `SUPPRESSED` status not a
  silently-missing row, idempotency (duplicate event redelivery produces zero duplicate delivery rows).
- **Dispatch-worker tests**: backoff schedule advances `next_retry_at` correctly, `FAILED` after exhausting
  attempts, device-token `is_valid` flips correctly on a `retryable=False` push result.
- **Campaign tests**: segment-filter resolution against real seeded users (matches expected audience),
  confirmation-threshold gate rejects an unconfirmed large send, scheduled campaign fires at the right
  time (or not before it), cancellation of a `SCHEDULED` campaign prevents any send.
- **Purge/saga integration test**: extends the existing `UserDeletionService` test suite (Priority 1) to
  cover notification-service as a new saga step.
- **Live dev-stack verification** (same discipline as every prior increment in this project): insert a
  real triggering condition (e.g. a real `SubscriptionExpiredEvent`-equivalent row/publish), confirm a real
  delivery row progresses to `SENT` (against a real or stubbed SMTP relay, confirmed with you which is
  available in this dev environment), confirm the in-app notification appears via the creator-facing API,
  confirm the admin delivery-log view shows it, confirm a hard-deleted user's rows are gone/anonymized per
  step 9.
- **Explicit, permanent limitation to state in every report**: push E2E against live APNs/FCM/Web-Push is
  not achievable without credentials — tests prove the abstraction and retry/error-handling logic
  correctly, not actual delivery to a real device.

---

## 17. Risks and open decisions

Items genuinely requiring your confirmation before or during implementation — not decided unilaterally:

1. **SMTP relay for notification-service**: reuse auth-service's existing SMTP relay/credentials
   (duplicated into notification-service's own `.env`, same physical mailbox) for launch, or provision a
   separate relay/from-address (e.g. `notifications@sendlo.app` vs. `noreply@sendlo.app`) to keep OTP/
   security email visually distinct from product notifications? Recommend the latter for deliverability
   reputation isolation (a bulk product-notification bounce/spam-complaint shouldn't risk OTP email
   deliverability), but this needs a real mailbox/relay decision from you.
2. **Marketing opt-in default**: `notification_preferences.marketing_opt_in` defaults to `false` (opt-in
   required) in this design — this is a legal/compliance call (CAN-SPAM/GDPR-adjacent, depending on your
   user base's jurisdictions), not a technical one. Confirm before implementation.
3. **Confirmation-threshold value** for large manual sends (H2 proposed >100 recipients, tunable) — confirm
   the actual default, and whether it should be a Settings-table value (not yet built, per the original
   spec's §28 Settings scope) or a config constant for now with Settings wired later.
4. **Delivery-log retention window**: no retention/archival policy is designed here (matches H6's
   audit-log retention still being an open compliance call, not yet resolved for `admin_audit_log` either)
   — `notification_deliveries` will grow unbounded without one. Recommend deciding this alongside H6's
   audit retention decision, not independently.
5. **APNs/FCM/VAPID credential acquisition** — who owns getting these (Apple Developer account + push
   certificate, Firebase project + service account, VAPID keypair generation) and by when — blocks step 5
   of §15 from ever reaching real E2E regardless of how complete the code is.
6. **"Workflow paused" / "workflow limit-reached" notification types** (named in the original spec's H7
   catalog) — no corresponding real product state was found in `workflow_engine.py` during this audit.
   Confirm whether these are: (a) product features that don't exist yet and are out of scope until they
   do, or (b) an existing state under a different name I should re-search for, or (c) something to newly
   define. Not designed here as if the state already exists.
7. **`AuthSecurityEvent`/`UserRegisteredEvent` — full migration vs. supplementary**: should
   notification-service's async welcome-email/security-notification path *replace* auth-service's existing
   synchronous `_notify_best_effort` calls, or run alongside it (auth-service keeps its own best-effort
   sync notices for the handful of cases it already covers; notification-service adds net-new categories
   like welcome email that don't exist today)? This plan assumes the latter (additive, not a replacement of
   working code) — confirm.
8. **`FreePlanChangedEvent`** has no `user_id` (platform-wide). Out of scope for per-user notification
   delivery in this design — flag if you want a platform-wide "all free users" broadcast triggered
   automatically by this event (as opposed to an admin manually composing one via the campaign UI, which
   already covers this case).
9. **SMS scope**: per your prompt ("SMS where existing infrastructure supports it") — this plan builds
   `Msg91SmsProvider` for completeness but wires it to zero rules at launch, since the only current SMS use
   case (OTP) stays synchronous in auth-service per H4. Confirm there's no other SMS notification category
   you want active at launch (e.g. critical security SMS alerts) — if so, it's a small addition once the
   provider exists.
10. **Scheduled-poller interval** (proposed 15 minutes for the three "-soon" checks) — a tighter interval
    means more timely warnings but more load against payment-service/usage-service/instagram-service's read
    APIs; confirm an acceptable interval or whether it should be per-check-type configurable.
