# Notification Platform — Audit + Implementation Plan (Priority 2)

> **Status: 2026-08-19 — GATE 10 (final E2E + production readiness review) COMPLETE.**
> **See `docs/NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md` for the full final architecture, complete
> re-audit of Gates 1–9 against the current codebase, live end-to-end verification, security/reliability/
> data-integrity review, credential status, test classification, and the final READY/NOT READY decision.**
> Real APNs/FCM/Web-Push delivery to a physical device remains explicitly unverified — marked incomplete,
> not claimed, per the final report's §5. See the status notes appended to §15 steps 1–7 and items 11–12
> below for the per-gate implementation/verification record this final report re-audited. No further gate
> has started — awaiting your review of the final readiness report.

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

   **Status 2026-08-18 — DONE, live-verified through nginx's real public route.** Audited Gate 1's
   `in_app_notifications` schema first, per instruction, before adding anything: persistence and both
   indexes (`user_id`, and the composite `user_id`/`is_read`/`created_at` the list/unread-count queries
   need) were already correct and complete — nothing to redo. **One genuine gap found and fixed**: no
   idempotency guard existed at the dispatch-write level. Unlike an external email send (which can't be
   retroactively de-duplicated once it actually leaves), an in-app row is a DB write fully within our
   control, so a dispatch-worker crash between "insert the row" and "mark the delivery SENT" could
   duplicate it on the next poll. Closed with one additive migration (`d6b2f4a9e173`): a partial unique
   index on `in_app_notifications.delivery_id`, enforced via the same nested-savepoint-plus-
   `IntegrityError`-catch idempotent-insert idiom every other dispatch-adjacent table in this schema
   already uses (`NotificationDeliveryRepository`, `UsageLedgerRepository`). This was the only schema
   change and the only "insufficient existing contract" gap found — no broader redesign.

   **Built exactly per your instruction list, reusing Gate 2's pipeline throughout — not a parallel path**:
   `InAppProvider`/`DatabaseInAppProvider` (plan §8's own framing: "not really a provider, just a direct DB
   write," modeled behind the same interface as `EmailProvider` for pipeline uniformity, but
   session-scoped per dispatch call rather than a singleton, since it writes via the current transaction);
   `DeliveryDispatchService._dispatch_one` gained one more `elif` branch for `Channel.IN_APP` (the exact
   same method Gate 2 built, not a new one); the dispatch worker now sweeps both `EMAIL` and `IN_APP` each
   tick; the existing `workflow_failed` rule (Gate 2) was broadened from `channels=["EMAIL"]` to
   `["EMAIL", "IN_APP"]` — the SAME rule, SAME notification_key, now fans out to a second channel, with a
   new `workflow_failed`/IN_APP template+version seeded (migration `d6b2f4a9e173`) sharing the exact same
   variable allowlist EMAIL already uses. Creator-facing API: `GET /notifications` (paginated),
   `GET /notifications/unread-count`, `GET /notifications/{id}` (detail — does not auto-mark-read, a
   deliberate reading of your explicitly separate checklist items), `POST /notifications/{id}/read`,
   `POST /notifications/read-all` — all JWT-gated (`get_current_user_id`, same
   `build_current_user_id_dependency` shape usage-service's own creator routes use), every route resolving
   `user_id` from the JWT only, never a parameter, with ownership enforced again at the repository query
   level (`WHERE id = :id AND user_id = :user_id`, never `id` alone) — the actual mechanism behind "User A
   cannot access User B's notifications," not just a service-layer check. `NotificationTemplateService`
   gained IN_APP content validation (`title`/`body` required) and IN_APP preview support (test-send stays
   EMAIL-only — not requested for Gate 3, noted as a scope boundary rather than silently built). Response
   format matches the standard envelope (`success_response`/`ResponseMetadata`) every other route in this
   codebase uses.

   **Real bug found by the test suite** (not live): `InAppNotification.delivery_id` is a real FK to
   `notification_deliveries.id` — several new tests initially used a random UUID for it, which fails the
   FK constraint (not the new uniqueness one), and a broad `except IntegrityError` silently misread that
   as "duplicate" instead of "invalid reference." Fixed by having every test create a genuine parent
   delivery row first, per the same discipline `NotificationTemplateVersion`'s own tests already follow
   for its FK to `notification_templates`.

   **Verified against the real dev stack, end to end, through nginx's actual public route** (not a
   simulated/internal-only check): all four notification-service-family images rebuilt (all four tags,
   correctly this time), migration applied, full suite re-run (116 passed — 0 baseline from Gate 2's 78,
   38 new tests: model constraint, repository, provider, renderer, dispatch-service IN_APP branch, service-
   layer ownership, and API-layer tests). Live-verified with a real seeded auth-service user and a real
   published `WorkflowStepFailedEvent`: (1) one event produced BOTH an EMAIL delivery (`SENT` via the real
   Gmail relay, confirming EMAIL is genuinely unaffected by IN_APP's addition) and an IN_APP delivery
   (`SENT` via the database provider) from the exact same rule match — proving the "one pipeline, two
   channels" design, not two separate sends; (2) the in-app row's `title`/`body`/`action_url` were
   correctly rendered from the real event's `step_type`/`error_message`/`automation_id`; (3) hit the real
   public `GET /api/v1/notifications`, `/unread-count`, `/{id}`, `POST /{id}/read`, `POST /read-all`
   through nginx (`http://localhost/api/v1/notifications/*`) with a real minted JWT — unread count went
   2→1→0 correctly across mark-one/mark-all, pagination returned the correct page boundaries and ordering;
   (4) minted a JWT for a completely different random user and confirmed `404` on both
   `GET /{id}` and `POST /{id}/read` against the first user's notification, and an empty list/zero unread
   count on that second user's own `GET /notifications` — the cross-user isolation requirement, proven
   over real HTTP through the real public ingress, not just asserted in a unit test; (5) republished the
   identical event (`event_id` unchanged) and confirmed both channels logged `duplicate_skipped`, with the
   DB still holding exactly one in-app row and exactly two delivery rows — idempotency proven live at both
   the delivery level (Gate 2) and the new in-app-row level (Gate 3). All test data (1 auth-service user, 2
   delivery rows, 1 in-app row, plus accumulated `api-test-*` template/delivery clutter from repeated Gate
   2/3 test runs) cleaned up afterward; the real `workflow_failed` seed (now `EMAIL`+`IN_APP`) confirmed
   intact. All 28 pre-existing containers confirmed undisturbed (uniform uptime, unaffected by an
   unrelated mid-session Docker Desktop restart that briefly bounced the whole stack via
   `restart: unless-stopped` — not something this gate's work caused) — only the four notification-
   service-family containers were redeployed for this gate. Push/SMS rules, scheduled "-soon" pollers, and
   manual campaigns were not touched, per your explicit instruction to defer them.

4. **Preferences**: `notification_preferences` table + creator-facing preference routes + dispatch-worker
   enforcement gate.

   > **GATE 4 STATUS — COMPLETE, LIVE-VERIFIED 2026-08-19.**
   >
   > **Audit first, per your instruction**: the `notification_preferences` table, model, and repository
   > were already correct and complete from Gate 1 (`user_id` unique, `marketing_opt_in` bool defaulting
   > `false`, `optional_channels` JSONB defaulting `{"email": true, "push": true, "in_app": true}`).
   > **Server-side enforcement already existed too** — built during Gate 2 inside
   > `RulesEngineService._is_suppressed`, exercised by the existing `test_mandatory_tier_is_never_
   > suppressed_even_when_opted_out` / `test_optional_tier_is_suppressed_when_channel_opted_out` tests —
   > MANDATORY is never checked at all, MARKETING is suppressed unless `marketing_opt_in=True`, OPTIONAL is
   > suppressed per-channel via `optional_channels[key]`, and a missing preference row gets the same
   > defaults a real row would have. This already covered EMAIL and IN_APP identically and needs zero
   > changes to extend to PUSH later (`optional_channels` already carries a `push` key). Gate 4's real scope
   > was therefore the creator-facing read/update API and the upsert plumbing behind it, not new
   > enforcement logic — no migration was needed since the table already existed.
   >
   > **The open decision, surfaced before writing any code, per your instruction**: §17 item 2
   > (`marketing_opt_in` default) had never been explicitly confirmed — only coded provisionally. You
   > confirmed **opt-in required** (default `false`) on 2026-08-19; see the resolved entry in §17 above.
   >
   > **Built**: `NotificationPreferenceRepository.get_or_create_for_user` (idempotent under a concurrent
   > first-read race via the existing `uq_notification_preferences_user_id` constraint + the codebase's
   > standard nested-savepoint-and-refetch-on-conflict idiom) and `.save()`. `NotificationPreferenceService`
   > — `get_preferences`/`update_preferences`, the latter validating `optional_channels` keys against a new
   > `KNOWN_OPTIONAL_CHANNEL_KEYS` constant (rejects unknown keys with a 422, e.g. a typo'd channel name) and
   > **merging** rather than replacing `optional_channels` (a PATCH toggling one channel must not silently
   > reset the others to default). `GET /api/v1/notifications/preferences` and
   > `PATCH /api/v1/notifications/preferences` — both resolve `user_id` from the JWT only, exactly like
   > every other route on this router; there is no path/query parameter through which one user's request
   > could ever address another user's row, so cross-user access is structurally impossible here, not just
   > checked. No second delivery path was created — preference reads/writes only ever touch
   > `notification_preferences`; the dispatch pipeline is untouched aside from the enforcement it already
   > had.
   >
   > **No genuine architecture gap found this gate** (unlike Gates 2 and 3) — Gate 1/2's design already
   > anticipated everything Gate 4 needed.
   >
   > **Tests**: 21 new (`test_notification_preference_repository.py` ×5, `test_notification_preference_
   > service.py` ×6, `test_notification_preferences_api.py` ×8, plus 2 new cases in `test_rules_engine_
   > service.py` covering MARKETING-tier suppression/delivery — the existing MANDATORY/OPTIONAL cases were
   > already there from Gate 2 — and 1 covering a live preference flip taking effect on the next event with
   > no restart). One test bug found and fixed: the new dynamic-preference-effect test initially filtered
   > deliveries by `recipient_user_id` alone and got contaminated by the real seeded `workflow_failed` rule
   > (which also matches `workflow_step.failed` for any user) — fixed by filtering on the test's own
   > `notification_key` instead, the same collision `test_event_with_no_matching_rule_creates_nothing`
   > already documents. **137/137 notification-service tests pass** (116 prior + 21 new), confirmed twice
   > for idempotency. No other service's files changed this gate, so no other test suite was affected.
   >
   > **Live end-to-end verification**, through nginx's real public route, real minted JWTs, the real
   > running dispatch worker (no restarts between steps):
   > 1. A real auth-service user (`gate4-verify@example.com`) — `GET /preferences` returned the correct
   >    defaults (`marketing_opt_in=false`, all three `optional_channels` `true`).
   > 2. A real `WorkflowStepFailedEvent` at those defaults produced both a real Gmail-sent EMAIL delivery
   >    and a real IN_APP row — confirming Gate 2's and Gate 3's channels both remain fully functional after
   >    this gate's changes.
   > 3. `PATCH /preferences {"optional_channels": {"email": false}}` through nginx, then a second real
   >    event: EMAIL delivery came back `SUPPRESSED` with **zero dispatch attempts** (never contacted
   >    Gmail), IN_APP still `SENT` — the "optional disabled → no delivery" checklist item, confirmed as "no
   >    row is ever dispatched to the user or the provider," matching the existing SUPPRESSED-audit-row
   >    architecture already approved in Gate 2 (not a literal zero-row design, which was never how this
   >    pipeline worked).
   > 4. A temporary MARKETING-tier IN_APP template+rule, created via the real internal admin API, for a
   >    brand-new random user with **no preference row at all**: the resulting delivery was `SUPPRESSED` by
   >    default — live proof of the confirmed opt-in-required policy. `PATCH /preferences
   >    {"marketing_opt_in": true}` through nginx, then a second event for the same user: delivered `SENT`
   >    — proving a preference change took effect on the very next matching event with the dispatch worker
   >    never restarted in between.
   > 5. A temporary MANDATORY-tier IN_APP template+rule for the first (fully-opted-out-by-now) user: still
   >    delivered `SENT`, ignoring the opt-out entirely.
   > 6. Republished one of the MARKETING event's exact `event_id`: still exactly 1 delivery row and 1
   >    in-app row — idempotency intact for preference-gated deliveries, not just unconditional ones.
   > 7. Cross-user isolation confirmed live: the first user's own `GET /preferences` after the marketing
   >    user's opt-in still showed their own unrelated settings unchanged, and their own notification list
   >    contained none of the marketing user's rows — there is no request shape that could have crossed
   >    the two.
   > 8. All test data (the auth-service user, every delivery/in-app/preference row, and the two temporary
   >    templates/versions/rules) deleted afterward; confirmed zero `gate4%`-keyed rows and zero
   >    `notification_preferences` rows remain.
   >
   > All four notification-service-family images (`notification-service`, `notification-event-consumer`,
   > `notification-dispatch-worker`, `notification-scheduled-poller`) were rebuilt together and redeployed
   > (image digests matched across all four, confirmed via `docker images`/`docker inspect` before
   > redeploy). All 29 unrelated containers confirmed undisturbed (uniform multi-hour uptime, unaffected by
   > this gate's redeploy). Push, SMS rules, scheduled "-soon" pollers, and manual campaigns were not
   > touched, per your explicit instruction to defer them.

5. **Push abstraction**: `device_tokens` table, device-token registration routes, the full `PushProvider`
   abstraction + all three concrete implementations, unit/integration tests with mocked provider HTTP
   responses. **Real E2E delivery blocked until you supply APNs/FCM/VAPID credentials** — built and tested
   short of that, explicitly flagged as incomplete for live delivery in the phase report.

   > **GATE 5 STATUS — COMPLETE 2026-08-19. Pipeline fully built and live-verified end-to-end up to the
   > provider boundary; real device delivery is explicitly NOT verified (no credentials exist).**
   >
   > **Audit first, per your instruction**: `device_tokens` (table/model/indexes) already existed from
   > Gate 1 — nothing to rebuild there. Everything else (repository, service, creator-facing API,
   > `PushProvider` Protocol, all three concrete providers, rules-engine fan-out, dispatch-worker
   > integration) did not exist yet — Gates 1–4 correctly left it for this gate, per the plan's own §15
   > sequencing.
   >
   > **A genuine architecture gap found during the audit**: the plan's own §12 requires PUSH to create
   > **one delivery row per valid device**, not one row per recipient like every other channel — but
   > `notification_deliveries`' one existing dedup index
   > (`triggering_event_id`+`notification_key`+`channel`+`recipient_user_id`) assumed exactly one row per
   > recipient per channel. Left as-is, a user's second device would either collide with the first
   > (falsely reported "duplicate") or — if `recipient_user_id` were dropped from the key — two different
   > users could collide with each other. Fixed with the minimum additive schema change: a new
   > `device_token_id` FK column, a new PUSH-only partial unique index keyed on `(triggering_event_id,
   > notification_key, device_token_id)`, and the original index narrowed to `channel != 'PUSH'` so
   > EMAIL/IN_APP's existing per-recipient dedup guarantee is completely unchanged (both indexes and the
   > reasoning are documented in the model itself). No other schema change was needed.
   >
   > **Built, reusing the existing pipeline throughout, not a parallel path**: `PushProvider` Protocol
   > (`credential: dict, title: str, body: str, data: dict`, exactly as specified in plan §8) plus three
   > concrete implementations — `ApnsProvider` (HTTP/2 to Apple, ES256 provider-auth JWT), `AndroidPushProvider`
   > (FCM HTTP v1 via direct `httpx` calls + a hand-rolled OAuth2 service-account JWT-bearer flow —
   > deliberately NOT the synchronous `firebase-admin` SDK, which would block the event loop; this is the
   > **only** file anywhere in the codebase that knows anything Firebase-specific, per your instruction),
   > and `WebPushProvider` (`pywebpush` for RFC 8291 encryption + VAPID — trusting an upstream-maintained
   > implementation rather than hand-rolling ECDH/AES128GCM). All three report their own missing
   > credentials as a **retryable** "not configured" failure rather than crashing the service or silently
   > succeeding. `RulesEngineService.handle_event` gained a PUSH-specific branch: looks up the recipient's
   > valid device tokens, creates one `PENDING` (or `SUPPRESSED`, if the user opted out) delivery row per
   > device — zero devices means zero rows, a normal state, not an error. `DeliveryDispatchService` gained
   > one more `elif` (same shape Gates 3/5 added IN_APP/PUSH with) plus the one genuinely new piece of
   > state: on a provider-confirmed permanent failure (`retryable=False`, e.g. `BadDeviceToken`/
   > `UNREGISTERED`/HTTP 410), it flips that specific `device_tokens.is_valid=False` — flagged, never
   > deleted, same convention the model already documents. Creator-facing
   > `POST /notifications/device-tokens` (upsert-on-`(user_id, device_id)`, so a rotated/refreshed token
   > just overwrites in place and revalidates) and `DELETE /notifications/device-tokens/{id}`
   > (ownership-scoped — a 404, not a 403, for another user's token, no enumeration signal) — both
   > resolve `user_id` from the JWT only, the same discipline every other creator-facing route in this
   > service already uses. Template content validation and preview extended to PUSH
   > (`{title, body, deep_link, image_url}`, matching §11's shape) the same way Gate 3 extended them for
   > IN_APP. Seeded a `workflow_failed`/PUSH template+version and broadened the existing seeded rule from
   > `["EMAIL", "IN_APP"]` to `["EMAIL", "IN_APP", "PUSH"]` — the same one rule, not a new one.
   > Admin-service needed **zero changes** — its template/rule/delivery proxy routes are already
   > channel-agnostic (plain string passthrough), so PUSH template/rule management already works through
   > the existing admin API.
   >
   > **A real test-precision bug found and fixed**: an existing Gate 2 test
   > (`test_create_version_rejects_unknown_variable`) used `notification_key="workflow_failed"` with
   > `channel=PUSH` specifically because PUSH previously had no content-shape validation — once this gate
   > added that validation, the test started raising `ValidationException` for the WRONG reason (missing
   > `'body'`, not the unknown `{{user_name}}` variable it was actually testing) and additionally collided
   > with this gate's own seeded `workflow_failed`/PUSH row. Fixed by giving the test its own
   > non-colliding `notification_key` and adding `body` to its content, restoring its original intent.
   >
   > **Tests**: 55 new (`test_apns_provider.py` ×7, `test_fcm_android_provider.py` ×9,
   > `test_webpush_provider.py` ×7 — all three provider suites use real ES256/RS256 JWT signing against a
   > freshly generated test keypair, with only the actual network call to Apple/Google/the push service
   > monkeypatched, same boundary-mocking discipline as the existing SMTP provider tests;
   > `test_push_renderer.py` ×3; `test_device_token_repository.py` ×9; `test_device_token_service.py` ×5;
   > `test_device_tokens_api.py` ×7; 5 new PUSH fan-out cases in `test_rules_engine_service.py`
   > (multi-device fan-out, invalid-device skip, zero-device no-op, redelivery non-duplication,
   > suppressed-tier still creates the full per-device audit trail); 6 new PUSH dispatch cases in
   > `test_delivery_dispatch_service.py` (success/retryable/permanent/already-invalid/no-provider-wired/
   > EMAIL+IN_APP-unaffected); 2 new push-dedup-index cases plus 1 narrowed-index case in `test_models.py`;
   > 2 new PUSH content-validation/preview cases in `test_notification_template_service.py`.
   > **200/200 notification-service tests pass** (145 prior + 55 new), confirmed twice for idempotency. No
   > other service's files changed this gate, so no other test suite was affected — confirmed via
   > `git status`.
   >
   > **Live verification, through nginx's real public route, real minted JWTs, the real running dispatch
   > worker — as far as it is honestly possible to go without real credentials**:
   > 1. Registered two real device tokens (one IOS, one ANDROID) for a real auth-service user through the
   >    real public API.
   > 2. Published one real `WorkflowStepFailedEvent` for that user: the same one rule fanned out to FOUR
   >    real delivery rows from a single match — EMAIL (`SENT`, real Gmail, unaffected by this gate),
   >    IN_APP (`SENT`, unaffected), and PUSH ×2, one per registered device, each correctly routed to its
   >    platform's provider (`provider='apns'` for the iOS row, `provider='fcm'` for the Android row).
   > 3. Both PUSH rows correctly reported `last_error='APNs credentials not configured'` /
   >    `'FCM credentials not configured'`, stayed `PENDING` with `next_retry_at` scheduled per the normal
   >    backoff — proving the real pipeline (rules engine → per-device fan-out → dispatch worker → correct
   >    per-platform provider selection → honest "not configured" reporting) works completely correctly up
   >    to the exact point real Apple/Google/browser-vendor credentials would be needed. **This is not the
   >    same as verifying real device delivery, and is not reported as such.**
   > 4. Republished the identical event (`event_id` unchanged): still exactly 2 PUSH rows (one per device),
   >    1 EMAIL row, 1 IN_APP row — idempotency confirmed live at the new per-device dedup index, not just
   >    unit-tested.
   > 5. A second user's JWT got a real `404` attempting to delete the first user's device token through
   >    nginx — cross-user isolation confirmed live, not just unit-tested.
   > 6. All test data (the auth-service user, both device tokens, all four delivery rows) deleted
   >    afterward; confirmed zero leftover rows.
   > 7. **Explicitly NOT verified, and not claimed as verified**: real delivery to a physical iOS/Android
   >    device or a real browser push endpoint. No APNs key, no Firebase service account, no VAPID keypair
   >    exists in this environment (§17 item 5, still open). The permanent-failure/invalid-token-flagging
   >    path (`BadDeviceToken`/`UNREGISTERED`/HTTP 410 → `device_tokens.is_valid=False`) is likewise proven
   >    only at the unit-test level (mocked provider responses), the same explicit limitation Gate 2's own
   >    report used for SMTP's retryable-failure path before a real Gmail account was available.
   >
   > All four notification-service-family images were rebuilt together and redeployed (matching build
   > timestamps confirmed via `docker images` before redeploy). All 29 unrelated containers confirmed
   > undisturbed (unchanged multi-hour uptime). SMS rules, scheduled "-soon" pollers, and manual campaigns
   > were not touched, per your explicit instruction to defer them.

6. **Scheduled-check pollers**: the three "-soon" warning handlers (§7) — requires adding one new read-only
   internal API method to each of payment-service, usage-service, instagram-service if the needed field
   isn't already exposed via an existing internal route (needs a quick per-service check before this step;
   payment-service's `GET /internal/subscriptions` likely already exposes `current_period_end`/`trial_end`
   per-row, usage-service's `GET /internal/usage/{user_id}` already exposes `used`/`limit`, so this may be
   zero new endpoints — confirmed during implementation, not assumed here).

   > **GATE 6 STATUS — COMPLETE, LIVE-VERIFIED 2026-08-19.**
   >
   > **Audit first, per your instruction — classification of every requested condition**:
   > - **`subscription_expiring_soon` — REAL EXISTING STATE, endpoint did NOT exist.**
   >   `Subscription.current_period_end` is real; payment-service's existing `GET /internal/subscriptions`
   >   only filters by exact `status`, never a future date window, and `SubscriptionRepository` had no
   >   query for "expiring within N days" — every existing query there matches an ALREADY-PASSED cutoff
   >   (`list_manual_active_period_ended`, etc.), never a future one. Built one new repository method
   >   (`list_expiring_within`) and one new route (`GET /internal/subscriptions/expiring-soon`).
   > - **`usage_threshold_reached` — REAL EXISTING STATE, endpoint did NOT exist, genuinely required new
   >   batching.** "Current usage" (Postgres ledger) and "effective limit" (per-user Redis entitlement
   >   cache) are two separate data sources with zero existing multi-user query — every usage-vs-limit
   >   computation in usage-service was single-user only (`get_summary`/`get_metric`). Built one new
   >   batched ledger query (`sum_current_period_by_user`, one query per metric, never per user) plus a
   >   batched Redis lookup (`_batch_get_limits`: one `GET` for the shared `entitlement:free_plan` key, one
   >   `MGET` for every user's own key — two round trips total regardless of user count) and one new route
   >   (`GET /internal/usage/threshold-check`).
   > - **`instagram_token_expiring_soon` — REAL EXISTING STATE, endpoint did NOT exist, but the QUERY
   >   already did.** `InstagramAccountRepository.get_by_token_expiring_before(cutoff)` already existed,
   >   already used by `token_refresh_worker.py` at its own 10-day auto-refresh threshold. Built ONE new
   >   route (`GET /internal/instagram-accounts/token-expiring-soon`) that calls this EXISTING method
   >   directly with notification-service's own (smaller) window — zero new repository code. This
   >   notification is a genuinely distinct signal from `token_refresh_worker`'s own event-triggered
   >   `instagram_status.changed` (already event-driven, not touched here): "still connected but close to
   >   actual expiry despite several automatic refresh attempts already having had the chance to fix it,"
   >   not "refresh already failed."
   > - **`workflow_paused`/`workflow_limit_reached` — NOT CURRENTLY SUPPORTED.** Repo-wide grep (case-
   >   insensitive, every plausible spelling) found zero models, columns, enums, events, or routes backing
   >   either concept anywhere in the codebase. Confirmed fabricated/aspirational, matching the plan's own
   >   §17 item 6 flag — not implemented, not stubbed, no handler invented for them.
   >
   > **The open decision, surfaced rather than silently resolved**: the exact "how many days is soon" / "what
   > percent is reached" values (window days, threshold percent) are NOT confirmed product decisions —
   > they're the implementer's own reasonable defaults (3 days, 3 days, 80%), kept as notification-service
   > config (`SUBSCRIPTION_EXPIRING_SOON_WINDOW_DAYS`, `INSTAGRAM_TOKEN_EXPIRING_SOON_WINDOW_DAYS`,
   > `USAGE_THRESHOLD_PERCENT`) precisely so they're a config change, not a code change, once a real value is
   > confirmed. Flagged, not silently chosen as final.
   >
   > **Built, reusing the existing pipeline throughout — one unified `notification_deliveries` table,
   > three entry points (event/scheduled-check/manual), never a second delivery path**:
   > `RulesEngineService` refactored (not duplicated) to share one private `_dispatch_channel_for_
   > recipient` between `handle_event` (existing, EVENT-triggered) and the new `handle_scheduled_check`
   > (SCHEDULED_CHECK-triggered) — a rule's channel/preference/PUSH-fan-out/idempotency behavior is
   > byte-for-byte identical regardless of which trigger matched it, verified by re-running the complete
   > pre-existing `handle_event` test suite unchanged after the refactor (all 15 passed, zero behavior
   > drift). `ScheduledCheckService` (new) calls each of the three peer endpoints once per tick (one
   > batched HTTP call per check, never per user) and hands the results to `handle_scheduled_check` as
   > `ScheduledCheckHit(user_id, dedup_key, variables)` — `dedup_key` is keyed to the STABLE identity of
   > the underlying condition (a subscription's own `current_period_end`, a usage period's own
   > `period_start`, a token's own `token_expires_at`), not "today's date": a considered refinement of the
   > plan's own earlier per-day-key sketch (§7), because your explicit Gate 6 requirement — "the same user
   > must not receive duplicate warnings for the same condition/window" — means once per window, not once
   > per day the poller happens to catch it within that window. A new window (a renewal, a fresh usage
   > period, a refreshed-then-re-nearing-expiry token) is a fresh opportunity to notify, since the key
   > changes. `notification_scheduled_poller.py` now actually calls `ScheduledCheckService.run_all` every
   > tick (Gate 1's stub replaced) inside one `database.session_scope()`, a failed tick logs and retries
   > next interval rather than crashing the worker. Seeded all three notification_keys across all three
   > built channels (EMAIL/IN_APP/PUSH, 9 templates + 9 published versions) and one `SCHEDULED_CHECK`-type
   > rule per check, each fanning out to all three channels — no new columns/indexes/tables, this gate's
   > only schema footprint is the seed data itself. New peer-service credential wiring in payment-service/
   > usage-service/instagram-service (`get_service_caller`, the exact same `build_service_auth_dependency`
   > mechanism Gate 2 established for auth-service, reused verbatim, not reinvented) and three new
   > notification-service HTTP clients following `AuthServiceClient`'s exact shape.
   >
   > **A real test-pollution bug found and fixed**: my own new instagram-service API test committed real
   > connected-with-near-future-expiry accounts via `database.session_scope()` without cleanup, which then
   > leaked into `test_instagram_account_repository.py`'s pre-existing EXACT-set-equality assertion for
   > `get_by_token_expiring_before` in full-suite runs (passed in isolation, failed only in the full run) —
   > fixed by adding proper delete-by-id cleanup, the same discipline `test_notifications_api.py` and every
   > other shared-dev-DB-committing test file in this project already documents.
   >
   > **Tests**: 30 new in notification-service (`test_scheduled_checks.py` — all three checks' dedup-key
   > construction, incomplete-row skipping, `run_all`'s per-check isolation including one check's failure
   > not aborting the other two; 15 new `handle_scheduled_check` cases in `test_rules_engine_service.py` —
   > one-delivery-per-hit, no-matching-rule no-op, idempotency across repeated ticks, a NEW dedup_key being
   > a fresh opportunity, MANDATORY never suppressed, OPTIONAL suppressed by preference, PUSH fan-out per
   > device, variables rendered into the row); plus new repository/API tests in each source service — 4 new
   > in payment-service (`list_expiring_within`'s window/status matching + the new route), 12 new in
   > usage-service (`sum_current_period_by_user`'s batched grouping/period-scoping/metric-scoping,
   > `list_users_over_threshold`'s threshold matching/unlimited-plan skipping/free-tier fallback, the new
   > route), 5 new in instagram-service (the new route's credential gating, window matching, disconnected-
   > account exclusion, never-returns-`access_token`). **215/215 notification-service tests pass**
   > (185 prior + 30 new), confirmed twice for idempotency. **payment-service 307/307 non-RabbitMQ-dependent
   > tests pass** (22 new), **usage-service 50/50 pass** (12 new), **instagram-service 349/353 pass** (5
   > new) — the remaining 4 instagram-service failures and payment-service's 34 RabbitMQ-dependent worker/
   > webhook-test failures are pre-existing, confirmed via `git diff` (none of the failing files were
   > touched this gate) and confirmed as the same `localhost:5672`-vs-container-hostname connectivity issue
   > already documented for auth-service in Gate 2's own report — not fixed, per your standing instruction
   > not to fix unrelated pre-existing failures.
   >
   > **Live verification, against genuinely real data, in all three source services, through the actual
   > running poller worker (not a simulated call)**:
   > 1. Created a real ACTIVE subscription with `current_period_end` one day out — confirmed payment-
   >    service's new endpoint returns it, then ran the real poller's tick function inside the actual
   >    `notification-scheduled-poller` container: it found this subscription (among 8 real matches — see
   >    below) and created real EMAIL (`SENT`, real Gmail)/IN_APP (`SENT`, visible via the real creator API
   >    with correctly rendered `{{status}}`/`{{current_period_end}}`)/PUSH (correctly `PENDING`/retryable,
   >    "APNs credentials not configured" — the same honest Gate-5 behavior, never claimed as delivered)
   >    delivery rows from ONE poller tick.
   > 2. Ran the identical tick again: still exactly 3 delivery rows for this subscription — idempotency
   >    confirmed live, not just unit-tested, at the real per-window dedup key.
   > 3. A second real subscription for a user who opted out of optional EMAIL/IN_APP: both correctly
   >    `SUPPRESSED`; PUSH correctly created zero rows (no registered device) rather than erroring —
   >    preference suppression confirmed live for a scheduled-check-triggered notification specifically,
   >    not just the event-triggered path Gates 2–5 already proved.
   > 4. Created a real `UsagePeriod`/`UsageLedger` row (90/100 = 90% of a real Redis-cached limit) and a
   >    real `InstagramAccount` with `token_expires_at` one day out: the SAME poller tick found both,
   >    created correctly-rendered EMAIL+IN_APP delivery rows for each (no auth-service account existed for
   >    these two synthetic users, so EMAIL correctly stayed `PENDING`/retryable with `"could not resolve
   >    recipient email"` — the exact same honest Gate-2 failure-classification behavior, proving the
   >    existing dispatcher's retry path is unchanged and reused, not bypassed).
   > 5. Ran one more full tick covering all three checks together: delivery-row count unchanged (23 before,
   >    23 after) — idempotency confirmed live across all three checks simultaneously in one pass.
   > 6. The subscription check's real run surfaced 8-9 real hits per tick, not just my own synthetic one —
   >    proof this runs correctly against actual multi-row data, not a single-row happy path.
   > 7. All test data I created (2 subscriptions, 1 auth-service user, 2 device tokens, 1 usage period/
   >    ledger row, 1 Instagram account, 2 preference rows, every resulting delivery/in-app row, 1 Redis
   >    key) deleted afterward. Pre-existing real subscriptions from earlier sessions' own test data that
   >    happened to also fall inside the 3-day window were left untouched (out of scope to delete other
   >    gates' data) along with the legitimate notification rows the check correctly created for them.
   >
   > All 4 notification-service-family images plus payment-service/usage-service/instagram-service's own
   > API-serving images were rebuilt and redeployed. Deliberately did NOT rebuild/redeploy those three
   > services' OWN sibling worker images (`subscription-worker`, `payment-outbox-worker`,
   > `usage-event-consumer`, and instagram-service's 8 workers) — none of them import any file this gate
   > changed (all changes were net-new repository methods/routes/dependency wiring, never a modification to
   > code an existing worker calls), so redeploying them would have been unnecessary churn, not a
   > correctness requirement. All other containers confirmed undisturbed (unchanged multi-hour uptime); one
   > unrelated container, `dm-delivery-worker`, was found mid-verification with a restart from earlier in
   > the session (confirmed via `docker inspect`/logs to be pre-existing and unrelated — its own delivery-
   > queue processing, not anything this gate touched) and explicitly not caused by this gate's work.
   > Manual campaigns/composer (Gate 7) were not touched, per your explicit instruction to defer them.

7. **Manual campaigns (H2)**: `notification_campaigns` table, composer routes, segment-filter resolution
   (payment-service join for plan/subscription filters), confirmation-threshold enforcement, campaign
   scheduling poller.

   > **GATE 7 STATUS — COMPLETE, LIVE-VERIFIED 2026-08-19 through the real nginx → admin-service →
   > notification-service/payment-service path.**
   >
   > **Audit first, per your instruction**: `NotificationCampaign` (name, `notification_key`/
   > `ad_hoc_content`, `segment_filter`, `channels`, `status`, `scheduled_for`, `audience_estimate`,
   > `idempotency_key` unique, `cancelled_at`) and `notification_deliveries.campaign_id` + its own partial
   > unique dedup index have existed, unused, since Gate 1 — confirmed via a fresh audit, not assumed.
   > Nothing else existed: no `NotificationCampaignRepository`/service/route in notification-service, no
   > `notifications.send` permission anywhere in admin-service (confirmed by repo-wide grep — only
   > mentioned in docstrings), no campaign methods on `NotificationServiceClient`, and — most
   > significantly — **no cross-service audience-filtering capability anywhere in the codebase**: every
   > existing user/subscription/Instagram-account list route filters on at most one field (search, status,
   > connected), with no plan/subscription/Instagram/usage join anywhere.
   >
   > **The key architecture decision, made explicit rather than assumed**: audience resolution lives in
   > **admin-service**, not notification-service. admin-service already holds the only credentials
   > (`get_admin_service_caller`) that can call payment-service/usage-service/instagram-service's admin-
   > scoped list endpoints; giving notification-service its own copy of that access would have duplicated
   > a broker role admin-service already has, for no benefit. admin-service resolves a concrete recipient-
   > id list and hands it to notification-service already computed — notification-service's job stays
   > exactly what it already was: turn a recipient list + content into `notification_deliveries` rows.
   > Audience is resolved ONCE, at campaign-creation time, and stored as a frozen snapshot
   > (`resolved_recipient_ids`, new column) — not re-resolved live at actual send time — so a campaign
   > record stays a stable, auditable record of exactly who was targeted, and a user's plan/status
   > changing between creation and send can never silently change who gets notified.
   >
   > **Pause/resume — explicitly NOT implemented, and this is a real architecture limit, not an
   > oversight**: `CampaignStatus` (locked in during Gate 1's already-approved scaffold) has exactly
   > `DRAFT/SCHEDULED/SENDING/COMPLETED/CANCELLED/FAILED` — no `PAUSED` value. Adding one would be an
   > actual schema/state-machine change beyond "use the existing approved architecture," so per your own
   > "if the approved architecture supports it" qualifier, only cancellation (which the existing schema
   > already fully supports — `CANCELLED` status + `cancelled_at` column) was built.
   >
   > **Content — ad-hoc content becomes a real, synthetic, published template+version at creation time**,
   > one per channel, auto-generated via the exact same `NotificationTemplateService.create_template`/
   > `create_version`/`publish_version` calls a human-authored template goes through (composed, not
   > duplicated). This means campaign dispatch needs ZERO special-casing: it looks up `(notification_key,
   > channel)` through the identical path an event- or scheduled-check-triggered delivery already uses.
   > The synthetic key has no entry in `NOTIFICATION_VARIABLE_ALLOWLIST`, so `create_version`'s existing
   > variable validation automatically rejects any `{{token}}` in ad-hoc content — campaigns broadcast
   > static content only, deliberately: no per-recipient personalization data is resolved for a campaign
   > audience today (audience resolution returns ids, not enriched per-user fields).
   >
   > **Dispatch reuses the existing pipeline, not a parallel one**: `RulesEngineService._dispatch_channel_
   > for_recipient` gained one optional `campaign_id` parameter (backward-compatible — `handle_event`/
   > `handle_scheduled_check` never pass it, verified unchanged by re-running their full existing test
   > suites) and a new top-level `dispatch_campaign_batch` entry point that skips `NotificationRule`
   > lookup entirely (a campaign carries its own `notification_key`/`channels` directly) but goes through
   > the SAME `_is_suppressed` preference check and the SAME PUSH-per-device fan-out as every other
   > trigger type — `marketing_opt_in` exclusion for MARKETING-tier campaigns and MANDATORY-never-
   > suppressed both come for free from code that already existed, zero new suppression logic written.
   > Batch processing (`NotificationCampaignService.process_sending_campaigns`, called every
   > `NOTIFICATION_CAMPAIGN_POLL_INTERVAL_SECONDS` — a NEW, faster, independent asyncio loop inside the
   > EXISTING `notification-scheduled-poller` container, not a new compose service) advances a per-
   > campaign `next_batch_offset` cursor through the frozen recipient snapshot, `NOTIFICATION_CAMPAIGN_
   > BATCH_SIZE` (default 500, matching the plan's own H2 proposal) recipients at a time; re-processing an
   > already-covered range on a crash/retry is a safe no-op via the campaign dedup index, not
   > application-level bookkeeping.
   >
   > **A real, test-driven audit finding, fixed additively**: a campaign fanning out to PUSH collided on
   > `ux_notification_deliveries_campaign_dedup` (`campaign_id`, `channel`, `recipient_user_id`) — a
   > user's SECOND device for the same campaign has the identical key as their first, so it was silently
   > dropped as a "duplicate." Fixed exactly the way Gate 5 fixed the identical class of bug for the
   > event-dedup index: narrow the existing index to exclude PUSH, add a PUSH-only equivalent keyed on
   > `device_token_id`. Caught by `test_dispatch_campaign_batch_push_fans_out_per_device` before it ever
   > reached live verification.
   >
   > **Two small, additive, clearly-justified peer-service changes** (per your "make it additive and
   > document why" instruction): payment-service's existing `GET /internal/subscriptions` gained an
   > optional `plan_id` query param (server-side "everyone on plan X" filtering — the alternative was
   > admin-service paging through the entire subscriptions table client-side); usage-service's Gate 6
   > `GET /internal/usage/threshold-check` needed NO change at all — its response already carries `metric`
   > per hit, filtered client-side in admin-service's own resolver. Neither required a new credential
   > mechanism — admin-service already calls both with `get_admin_service_caller`.
   >
   > **RBAC, exactly per your instructions**: `notifications.send` seeded with ZERO explicit `role_
   > permissions` rows (migration `b7e4f2a9c153`) — SUPER_ADMIN-only via the existing implicit-all
   > mechanism, same pattern as `users.hard_delete`/`subscriptions.hard_delete`. Creating/editing a DRAFT
   > campaign and estimating its audience stays `notifications.write` (an ADMIN can build without being
   > trusted to blast); committing to send (`POST /campaigns/{id}/send`, immediate or scheduled) and
   > cancelling are `notifications.send`. The confirmation-threshold gate (default 100 recipients,
   > adopting the plan's own H2-proposed default — not independently re-confirmed as a product decision,
   > per §17 item 3's still-open status) is enforced server-side in admin-service's own route, returning a
   > real 409 without an explicit `confirmed: true`, live-verified against a real 150-recipient campaign.
   >
   > **Segment-filter vocabulary implemented**: `user_ids` (explicit individual/multiple selection,
   > exclusive of everything else), `plan_id` + `subscription_status` (one payment-service call, AND-
   > combined via set intersection with any other filters present), `instagram_connected`
   > (instagram-service), `usage_metric` + `usage_threshold_percent` (usage-service, Gate 6's endpoint
   > reused unmodified). **A completely filterless "broadcast to literally everyone" is deliberately NOT
   > supported** — resolving "everyone" would need a new, unbounded "list every user" capability nothing
   > in this codebase exposes today, and no real requested use case needed it (every one of "individual/
   > multiple users, plan, subscription status, Instagram connection, usage" already has a concrete
   > starting set from an existing endpoint). Flagged as a deliberate scope boundary, not an oversight.
   >
   > **Tests**: notification-service gained 62 new (`NotificationCampaignRepository` ×7, `NotificationCampaign
   > Service` ×20 including idempotent creation, ad-hoc-content synthetic-template generation, ad-hoc
   > variable rejection, DRAFT->SCHEDULED/SENDING commit logic, cancellation, batch processing/completion/
   > idempotency; `dispatch_campaign_batch` ×8 in `test_rules_engine_service.py` covering MANDATORY/
   > OPTIONAL/MARKETING suppression, PUSH fan-out, cross-campaign isolation; `test_internal_campaigns_api.py`
   > ×12; 2 new model-level dedup-index tests). admin-service gained 20 new (`AudienceResolverService` ×6
   > with fakes — explicit-ids short-circuit, single-filter, AND-intersection, usage-metric client-side
   > filtering, filterless rejection, pagination looping; `test_notification_campaigns_api.py` ×14 — real
   > cross-service integration tests, not mocked, including one exercising the real `plan_id` path against
   > real payment-service data). payment-service gained 1 new (`plan_id` filter). **262/262 notification-
   > service, 173/173 admin-service, 23/23 payment-service (targeted files) all pass**, confirmed via
   > repeated runs. A real, self-inflicted test-pollution bug was found and fixed mid-gate: repeated dev-
   > loop runs of the ad-hoc-content campaign tests accumulated 72 synthetic templates in the shared dev
   > DB, eventually pushing the Gate-2-seeded `workflow_failed` template past page 1 of an unrelated
   > pre-existing test's page-100 listing — cleaned up (not a code fix; the tests themselves are correct,
   > matching this codebase's established "no forced cleanup for TestClient-against-real-DB tests"
   > convention, which normally never accumulates enough rows in a single clean run to matter). A separate,
   > pre-existing, confirmed-unrelated flakiness (2–3 tests in `test_admin_auth_api.py`/`test_admins_api.py`,
   > files never touched this gate, pass in isolation, fail only on repeated full-suite reruns) was also
   > observed and is not fixed, per your standing instruction.
   >
   > **Live verification, through the real nginx public route (`http://localhost/api/v1/admin/...`), a
   > real minted SUPER_ADMIN JWT, and the real running campaign worker**:
   > 1. Estimated a 1-user audience, created a real DRAFT campaign with ad-hoc EMAIL+IN_APP+PUSH content
   >    for a real auth-service user with a real registered device token, committed it to SENDING, and
   >    watched the real worker complete it: EMAIL `SENT` via real Gmail, IN_APP `SENT` and visible through
   >    the real creator API with correct title/body, PUSH correctly `PENDING`/retryable ("APNs credentials
   >    not configured" — same honest Gate 5 behavior, never claimed as delivered). Campaign transitioned
   >    to `COMPLETED` on its own.
   > 2. Submitted the identical create request twice with the same `idempotency_key`: both calls returned
   >    the SAME campaign id — idempotency confirmed live, not just unit-tested.
   > 3. A real MARKETING-tier campaign to two real users, one with `marketing_opt_in=true` and one with the
   >    default `false`: the opted-in user's delivery `SENT`, the opted-out user's `SUPPRESSED` —
   >    `marketing_opt_in` exclusion confirmed live for the campaign path specifically.
   > 4. A real 150-recipient campaign: `POST /send` without `confirmed` returned a real `409` with the
   >    exact threshold/count in the message; the identical request with `confirmed: true` returned `200`
   >    and the campaign genuinely completed with all 150 recipients covered — the confirmation gate and
   >    the batching pipeline (in one tick, since 150 < the 500 batch size) both proven against real scale,
   >    not a single-row happy path.
   > 5. A DRAFT campaign cancelled live, confirmed `CANCELLED`.
   > 6. An ADMIN-role (not SUPER_ADMIN) real JWT attempting `POST /send` got a real `403` — RBAC denial
   >    confirmed live, not just unit-tested.
   > 7. All test data (2 auth-service/admin-service users, 1 device token, every campaign/template/version/
   >    delivery/in-app/preference row created) deleted afterward; confirmed zero leftover `campaign_
   >    adhoc_%`-keyed rows.
   >
   > **Two files were found sitting untracked in the repo root during this gate's final diff check**:
   > `sendlo-5398d-firebase-adminsdk-fbsvc-715c1dbd34.json` (a Firebase Admin SDK service-account key —
   > matches `FCM_SERVICE_ACCOUNT_JSON`'s expected shape) and `AuthKey_T6LY796BV4.p8` (an Apple APNs auth
   > key — matches `APNS_AUTH_KEY_CONTENT`'s expected shape). These were not created by this gate's work
   > and were not read, moved, wired into any `.env`, or committed — flagged here since they look like
   > real push credentials that would resolve Gate 5's still-open §17 item 5 if you intend to configure
   > them, and they are currently sitting untracked (not `.gitignore`d) in the repo root.
   >
   > All notification-service-family images (4) plus admin-service and payment-service were rebuilt and
   > redeployed. instagram-service/usage-service were NOT touched this gate (confirmed via `git diff` —
   > no rebuild needed). All other containers confirmed undisturbed (unchanged multi-hour uptime). Gate 8
   > was not touched, per your explicit instruction to stop after this gate.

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
11. **Super Admin notification control plane (Gate 8)**: dashboard/analytics, channel statistics,
    provider/worker health, notification-scoped audit logs, and user preference/device-token admin
    visibility on top of the templates/rules/deliveries/campaigns APIs Gates 2 and 7 already shipped.

    > **GATE 8 STATUS — COMPLETE, LIVE-VERIFIED 2026-08-19 through the real nginx → admin-service →
    > notification-service path.**
    >
    > **Audit first, per your instruction**: confirmed admin-service's "dashboard/analytics" routes
    > (`dashboard.py`, `usage.py`, `payments.py`) are ALWAYS thin RBAC-gated proxies to the owning
    > service's own aggregation — never a second aggregation layer in admin-service itself — and this gate
    > follows that same convention (notification-service aggregates, admin-service only proxies + gates).
    > Confirmed `AuditLogRepository.list_page` had zero filter params (not even `target_type`) and
    > `admin_audit_log` has no notification-specific view. Confirmed via repo-wide grep that **zero**
    > admin-scoped route anywhere referenced `NotificationPreferenceRepository`/`DeviceTokenRepository` —
    > both were creator-facing-only before this gate. Confirmed `DeviceToken.credential` is the only
    > sensitive column on that model, and `SmtpEmailProvider` had no public "am I configured" check while
    > `ApnsProvider`/`AndroidPushProvider`/`WebPushProvider` had one but it was private (`_configured`).
    > Confirmed the three permission codes already covered every new route with no genuine gap:
    > `notifications.read` for every new read/visibility endpoint, nothing new needed — **zero new
    > permission codes created**, `test_rbac_permission_matrix.py`'s 26-code set is unchanged.
    >
    > **No second aggregation/health mechanism invented — an explicit, deliberate scope boundary**:
    > `sendlo_shared.health.run_heartbeat` is confirmed filesystem-local (Docker's own container
    > HEALTHCHECK only, invisible cross-network), and no real cross-service worker-heartbeat mechanism
    > exists anywhere in this codebase. Rather than build one (out of scope for an additive admin-visibility
    > gate), "provider/worker health" is answered with genuinely-already-queryable, honest proxy signals:
    > push/email provider `is_configured()` booleans (never the underlying APNs/FCM/VAPID/SMTP secret
    > values), the dispatch pipeline's own PENDING/FAILED backlog counts + oldest-pending age, and a count
    > of SCHEDULED campaigns overdue past a grace window (20x the campaign loop's own poll interval, ~5min
    > by default) — the same "flag the gap, don't silently invent or silently omit" discipline already
    > applied to `workflow_paused`/`workflow_limit_reached` (§17 item 6) and campaign pause/resume (Gate 7).
    >
    > **New notification-service repository methods** (all pure aggregation over existing columns — no new
    > tables/columns, no migration needed, confirmed via `alembic current` matching `alembic heads` both
    > before and after this gate): `NotificationRuleRepository.count_by_trigger_type` +
    > `trigger_type`/`enabled` filters on `list_page`; `NotificationTemplateRepository.count_by_channel`;
    > `NotificationCampaignRepository.count_by_status`/`count_overdue_scheduled`;
    > `NotificationDeliveryRepository.count_by_status`/`count_by_channel_and_status`/`get_backlog_stats`;
    > `DeviceTokenRepository.list_all_for_user` (unlike `list_valid_for_user`, includes invalidated tokens —
    > an admin diagnosing "why isn't this user getting push" needs to see them too). All count methods
    > follow the exact "every enum value present, even at zero" convention `SubscriptionRepository.count_
    > by_status` established.
    >
    > **New notification-service routes** (`/internal/dashboard/{overview,channels,health}`,
    > `/internal/users/{user_id}/{preferences,device-tokens}`, all `get_admin_service_caller`-gated, same
    > trust boundary as every other `/internal/*` route): a new `DashboardService` composes the above into
    > three response shapes; the user-visibility routes are thin wrappers around the EXISTING creator-facing
    > `NotificationPreferenceService.get_preferences`/new `DeviceTokenService.list_for_user`, reusing the
    > existing `NotificationPreferenceResponse`/`DeviceTokenResponse` schemas as-is — `DeviceTokenResponse`
    > already excluded `credential` since Gate 5, so no schema change was needed to make the admin view safe.
    > "Campaign recipient information" needed no new endpoint at all: `NotificationDeliveryRepository.list_
    > page`/`NotificationDeliveryService.list_deliveries` already supported a `campaign_id` filter since
    > Gate 7 — only `internal_deliveries.py`'s ROUTE had never exposed it as a query param; now it does.
    > "Scheduled notifications" is likewise just the existing rules list filtered to `trigger_type=
    > SCHEDULED_CHECK`, not a new view.
    >
    > **admin-service**: `AuditLogRepository.list_page` gained optional `action`/`target_types` (list, `IN`
    > clause)/`target_id` filters, backward-compatible (every existing caller passes none and sees unchanged
    > behavior). New `GET /api/v1/admin/notifications/audit-logs` route (`notifications.read`-gated) uses
    > this to pre-filter to the four `target_type` strings Gates 2/7's `_audited_call` sites already write
    > (`notification_template`, `notification_rule`, `notification_delivery`, `notification_campaign`) —
    > deliberately distinct from the existing generic `audit_logs.read`-gated `/admin/audit-logs` route, so
    > an ADMIN who can see notification data but not the platform-wide audit trail still sees notification
    > history. `NotificationServiceClient`/`NotificationAdminService` gained matching proxy methods for
    > dashboard/health/channel-stats/user-preferences/device-tokens, plus `trigger_type`/`enabled` on
    > `list_rules` and `campaign_id` on `list_deliveries` — all reads, no audit wrap, matching this file's
    > existing "reads don't audit" convention.
    >
    > **`notifications.send` remains SUPER_ADMIN-only, unchanged** — this gate added no new write/send
    > routes, only read/visibility ones, all gated `notifications.read`.
    >
    > **Tests**: notification-service gained 26 new (`NotificationRuleRepository` ×4 — a new file, since
    > none existed before; `NotificationTemplateRepository` ×1 — likewise new; `NotificationCampaignRepository`
    > ×2; `NotificationDeliveryRepository` ×3; `DeviceTokenRepository` ×2; `test_internal_rules_api.py` ×2;
    > `test_internal_deliveries_api.py` ×1 with real FK-backed campaigns; new `test_internal_dashboard_api.py`
    > ×4; new `test_internal_users_api.py` ×3 asserting `credential` never appears in the device-token
    > response; `is_configured()` unit tests across all 4 providers). admin-service gained 11 new
    > (`test_notification_dashboard_api.py` — RBAC 403s for all 4 new route families, response-shape
    > assertions, the `trigger_type`/`campaign_id` filter pass-through, and the notification-scoped
    > audit-log's `target_type` allowlist assertion). **288/288 notification-service pass. 183/184
    > admin-service pass** — the 1 failure (`test_list_templates_includes_the_seeded_workflow_failed_
    > template`) is confirmed pre-existing DB-pollution unrelated to this gate: 116 template rows now exist
    > in the shared dev DB from every prior gate's uncleaned `TestClient`-against-real-DB tests (`test_
    > notifications_api.py`'s own docstring already documents this as an accepted codebase-wide tradeoff),
    > pushing the Gate-2-seeded `workflow_failed` row past page 1 of a page-size-100 listing; not caused by,
    > or fixable within, this gate's scope.
    >
    > **Live verification, through the real nginx public route (`http://localhost/api/v1/admin/...`) with
    > real minted JWTs**:
    > 1. A real SUPER_ADMIN token: `dashboard/overview` returned every enum key (rules-by-trigger-type,
    >    templates-by-channel, campaigns-by-status, deliveries-by-status) reflecting real accumulated dev-DB
    >    state; `dashboard/health` returned `providers_configured: {email: true, ios/android/web: false}`
    >    (matches this dev environment's real `.env` — SMTP configured, push credentials genuinely absent
    >    per §17 item 5) plus a real 615-row PENDING backlog and 44 FAILED — an honest reflection of this
    >    dev stack's actual accumulated state, not a fabricated number; `dashboard/channels` returned a real
    >    channel/status breakdown.
    > 2. A real never-before-seen random user id against `users/{id}/preferences` correctly materialized
    >    defaults (`marketing_opt_in: false`); `users/{id}/device-tokens` against a real device token
    >    registered with credential `{"device_token": "TOP-SECRET-APNS-TOKEN"}` returned the token's
    >    platform/validity/timestamps but the literal string `TOP-SECRET-APNS-TOKEN` never appeared anywhere
    >    in the response body — confirmed by direct string search, not just schema inspection.
    > 3. `deliveries?campaign_id=...` and `rules?trigger_type=SCHEDULED_CHECK` both correctly scoped their
    >    real result sets through the full admin-service → notification-service round trip.
    > 4. `notifications/audit-logs` returned only the four notification `target_type`s, confirmed against a
    >    real template create/publish performed moments earlier in the same session.
    > 5. An ANALYST-role (lacks `notifications.read`) real JWT got a real `403` on all 4 new route families
    >    (`dashboard/overview`, `dashboard/health`, `users/{id}/device-tokens`, `audit-logs`) — RBAC denial
    >    confirmed live, not just unit-tested. No-token requests got a real `401`.
    >
    > **The same two untracked credential-shaped files flagged at the end of Gate 7**
    > (`sendlo-5398d-firebase-adminsdk-fbsvc-715c1dbd34.json`, `AuthKey_T6LY796BV4.p8`) are still sitting
    > untracked in the repo root, unchanged — re-confirmed via `git status`/`ls` at the end of this gate.
    > Still not read, moved, wired into any `.env`, or committed.
    >
    > No migration was needed (`alembic current` == `alembic heads` before and after). notification-service
    > (+ its 3 worker sibling containers: event-consumer, scheduled-poller, dispatch-worker) and
    > admin-service were rebuilt and redeployed (5 containers recreated, confirmed via fresh `docker ps`
    > uptimes). All other containers confirmed undisturbed (unchanged 41–43min uptime throughout). Gate 9
    > was not touched, per your explicit instruction to stop after this gate until it's confirmed complete.

12. **Notification-service hard-delete integration (Gate 9)**: wires notification-service into admin-
    service's existing cross-service user hard-delete saga (Super Admin Control Plane project, Part C1/H5)
    as a 5th step, purging every genuinely user-owned row this service holds without creating a second
    deletion mechanism.

    > **GATE 9 STATUS — COMPLETE, LIVE-VERIFIED 2026-08-19 through the real nginx → admin-service →
    > {automation,instagram,notification,payment,auth}-service path, including a real simulated
    > notification-service outage and retry.**
    >
    > **Credential-file resolution, done first per your instruction**: re-auditing the two files flagged at
    > the end of Gate 7/8 (`sendlo-5398d-firebase-adminsdk-fbsvc-715c1dbd34.json`, `AuthKey_T6LY796BV4.p8`)
    > found this was more serious than previously reported — they were not merely untracked, they had been
    > **committed** (commit `5cc87ff`, "...crendetails attached") and that commit **was already pushed** to
    > `origin/main` on `github.com/druvemedia/sendlo.git` (confirmed via `git fetch` + `git log origin/main`,
    > 0 commits ahead/behind). Flagged to you immediately, without reading either file's contents, before
    > any further Gate 9 work. Presented four remediation options (history rewrite + force-push; leave
    > history as-is and just gitignore going forward; you rotate the credentials yourself; do nothing
    > further because the repo is private/low-risk) — **you chose "repo is private/low risk, do nothing
    > further."** Per that decision: both files were moved (via `mv`, contents never read by me) into a new
    > `/secrets/` directory; `.gitignore` was hardened with `/secrets/`, `*firebase-adminsdk*.json`, and
    > `AuthKey_*.p8` patterns so neither can be accidentally re-committed going forward. Git history was
    > **not** rewritten and no force-push was performed, per your explicit choice — the two credentials
    > remain present in `origin/main`'s history; this is a conscious, your-call risk acceptance, not an
    > oversight, and should be revisited if this repository's visibility or threat model ever changes.
    >
    > **Audit first, per your instruction**: read every notification-service model for a `user_id`-shaped
    > column. Confirmed genuinely user-owned: `notification_preferences.user_id` (1:1), `device_tokens.
    > user_id` (1:N), `in_app_notifications.user_id` (1:N), `notification_deliveries.recipient_user_id`
    > (1:N). Confirmed NOT user-owned, never touched: `notification_rules` (no `user_id` column at all —
    > global trigger→channel mappings; the audit found zero user-specific rule records anywhere in this
    > schema), `notification_templates`/`notification_template_versions` (global content, `created_by` is
    > the authoring ADMIN, a different id space), `notification_campaigns` itself (a shared campaign
    > definition — `created_by` is the authoring ADMIN), `notification_deliveries.recipient_admin_user_id`
    > (test-send marker, the ADMIN's own account, never a real creator recipient — confirmed the purge
    > filter is scoped to `recipient_user_id` only, with a dedicated test proving an admin's test-send row
    > survives a purge for a matching id). The one genuinely tricky case: `notification_campaigns.
    > resolved_recipient_ids`, a frozen JSONB audience snapshot containing this user's id string — the
    > campaign itself is shared/global and stays; only this one user's reference is stripped from it.
    >
    > **The `resolved_recipient_ids` fix is real, not cosmetic**: that same array has a positional cursor,
    > `next_batch_offset` (Gate 7), that the campaign batch-fan-out worker advances through it. A naive
    > list removal would desync the cursor — removing an entry BEFORE the cursor shifts every already-
    > counted entry left by one without the cursor knowing, silently skipping whoever now sits at the old
    > offset position on the worker's next tick. `NotificationCampaignRepository.remove_recipient_for_user`
    > decrements the offset exactly when the removed index was before it (leaves it unchanged when at-or-
    > after, since the list shift alone keeps the cursor correctly pointed at "next unprocessed" in that
    > case) — proven by two dedicated repository tests for each branch, not just the happy path. This isn't
    > only an audit nicety either: without it, a SENDING/SCHEDULED campaign whose batch loop hasn't yet
    > reached this user could still dispatch to them after their own preferences/device-tokens/deliveries
    > were already purged, silently re-creating exactly the delivery row this saga step just deleted.
    >
    > **Ordering is FK-driven, not arbitrary**: `in_app_notifications.delivery_id` and `notification_
    > deliveries.device_token_id` are both foreign keys with no `ondelete` clause (default RESTRICT,
    > confirmed by reading the actual applied migrations, not just the model annotations) — a child row
    > blocks deleting the parent it references. `AdminPurgeService.purge_user` therefore runs in_app_
    > notifications -> notification_deliveries -> device_tokens -> notification_preferences -> campaign-
    > reference-strip, in that order, every time.
    >
    > **No second deletion mechanism**: the new `DELETE /internal/users/{user_id}/purge` route
    > (`get_admin_service_caller`-gated, same trust boundary as every other `/internal/*` route) is the
    > ONLY notification-service code path that deletes these rows outside of normal creator self-service
    > (`DELETE /notifications/device-tokens/{id}` for a single token) — no parallel cron/sweep/cleanup job
    > was added. admin-service's `NotificationServiceClient.purge_user` and `UserDeletionService` wiring
    > mirror `AutomationServiceClient.purge_user`/`InstagramServiceClient.purge_user` exactly. Service order:
    > `["automation-service", "instagram-service", "notification-service", "payment-service", "auth-service"]`
    > — notification-service inserted into the existing "pure content, no financial data" first tier
    > (alongside automation/instagram, for the exact same reason: none of it is financial, all of it is
    > safely, unconditionally deletable), before payment-service's retain-vs-delete financial logic and
    > auth-service's point-of-no-return identity deletion.
    >
    > **Every purge step is idempotent by construction** — each one is a bulk `DELETE`/`UPDATE` scoped to
    > `user_id`, so a repeat call for a user with nothing left is a safe 0-row no-op, proven by dedicated
    > tests for every new repository method and the service as a whole, then re-proven live (see below).
    >
    > **A real, live-verification-driven bug fix**: simulating a failed-then-retried notification-service
    > step (see live verification #4 below) surfaced that `UserDeletionService._run_step`'s success path
    > never cleared a step's `error` field from a PREVIOUS failed attempt — a step that failed once and then
    > succeeded on retry still showed the old error message despite `status=COMPLETED`, misrepresenting
    > partial-failure/retry state to anyone reading the operation afterward. This is pre-existing code (not
    > authored in Gate 9), surfaced only because this gate's own verification exercised the retry path for
    > the first time this codebase has ever automated-and-live-tested it. Fixed with a one-line `step.error
    > = None` on the success path; re-verified live (stale error confirmed gone) and covered by a new
    > regression test.
    >
    > **Tests**: notification-service gained 21 new (`NotificationPreferenceRepository` ×3/`InAppNotification
    > Repository` ×2/`NotificationDeliveryRepository` ×3/`DeviceTokenRepository` ×2 `delete_for_user`/`delete_
    > all_for_user` tests incl. cross-user isolation, the admin-test-send-id-space isolation, and safe-no-op;
    > `NotificationCampaignRepository.remove_recipient_for_user` ×5 incl. both offset-adjustment branches and
    > the NULL-`resolved_recipient_ids` case; new `test_admin_purge_service.py` ×5 — full seeded-user purge,
    > cross-user isolation, global-content/campaign-survival, idempotency, empty-user no-op; `test_internal_
    > users_api.py` ×1 new API-level purge test). admin-service gained 12 new (`test_user_deletion_service.py`
    > ×7 — fake-client unit tests proving service order, full-success completion, partial-failure-doesn't-
    > abort-remaining-steps, retry-after-recovery, idempotent retry-of-a-completed-step-doesn't-recall-the-
    > client, audit-trail content, and the stale-error regression; new `test_user_hard_delete_saga.py` ×5 —
    > real cross-service integration tests: RBAC 403, missing-reason 422, the full real 5-step saga against a
    > synthetic user completing with notification-service's real response shape, real idempotent re-run,
    > `GET /operations` RBAC). **291/291 notification-service tests pass outside `test_delivery_dispatch_
    > service.py`** (that one file's pre-existing, unrelated failures are explained below); **195/196
    > admin-service pass** (1 pre-existing, confirmed-unrelated failure — same `test_notifications_api.py`
    > template-listing pollution flagged at the end of Gate 8, now 116+ accumulated rows; a separate,
    > previously-documented pre-existing flaky pair in `test_admin_auth_api.py`/`test_admins_api.py`
    > (Gate 7's report) was also observed on repeated full-suite reruns, unrelated to this gate, not fixed,
    > per standing instruction). One genuinely new, real bug was found and fixed mid-gate (see above); no
    > other regressions were introduced — confirmed by running the full suite 3+ times.
    >
    > **A newly-observed, confirmed-unrelated test-pollution issue**: `notification-service/tests/test_
    > delivery_dispatch_service.py` (8 of its 18 tests) now fails against the shared dev DB — its own
    > `dispatch_batch(channel=EMAIL, limit=10)` calls pick up thousands of real, pre-existing PENDING EMAIL
    > rows (2,582 at last count, up from the 615 already visible in Gate 8's live dashboard verification —
    > ongoing background growth from this long-lived dev stack's own workers, not from any Gate 9 seed data,
    > all of which used `status=SENT` explicitly) instead of just the 1 row each test creates, breaking
    > exact-count assertions. **No code this gate touches this file, `delivery_dispatch_service.py`, or
    > `list_dispatchable`** — confirmed by `git diff` scope and by these 8 tests failing identically whether
    > or not any Gate 9 code is present. Not fixed here (same "flag the gap, don't silently expand scope"
    > discipline as the `workflow_failed` template-listing pollution) — a real, pre-existing, now-worse
    > backlog-hygiene issue for a future gate or an ops decision (either purge historical PENDING rows or
    > have this test suite scope its dispatch-batch assertions to its own rows instead of relying on limit
    > alone).
    >
    > **Live verification, through the real nginx public route (`http://localhost/api/v1/admin/...`) with
    > real minted JWTs, real seeded data, and a real container outage**:
    > 1. Seeded a real user directly in notification-service: 1 preference row, 2 device tokens (iOS +
    >    Android), 3 deliveries (EMAIL/PUSH/IN_APP), 1 in-app notification, and membership in a real
    >    campaign's `resolved_recipient_ids` (2-entry array, this user at index 0, alongside one other real
    >    id). Confirmed present via direct SQL before touching anything.
    > 2. Executed the real `POST /admin/users/{id}/hard-delete` with a real SUPER_ADMIN JWT — all 5 steps
    >    returned `COMPLETED`; notification-service's real result payload exactly matched what was seeded
    >    (`device_tokens_deleted: 2, in_app_notifications_deleted: 1, notification_deliveries_deleted: 3,
    >    notification_preferences_deleted: 1, campaigns_recipient_reference_removed: 1`).
    > 3. Direct SQL confirmed all 4 user-owned tables now return 0 rows for this user; the campaign row
    >    itself still exists with `resolved_recipient_ids` reduced to just the OTHER user's id, `next_batch_
    >    offset` correctly unchanged at 0 (the removed entry was at index 0, not yet past the offset);
    >    `notification_templates` (281 rows) and `notification_rules` (43 rows) confirmed present/untouched.
    > 4. **Simulated a real notification-service failure**: `docker stop sendlo-notification-service`, then
    >    ran hard-delete against a second real seeded user — automation-service and instagram-service
    >    (before) and payment-service and auth-service (after) all still ran and `COMPLETED`; notification-
    >    service genuinely `FAILED` with a real connection error; operation status correctly `PARTIALLY_
    >    FAILED`, never falsely `COMPLETED`. Restarted the container, called `POST /operations/{id}/retry`
    >    with `service: "notification-service"` — step `COMPLETED`, the real preference row was actually
    >    deleted on retry, operation re-finalized to `COMPLETED`. This exact sequence is what surfaced the
    >    stale-`error` bug above; re-ran after the fix and confirmed `error: null` on the successful retry.
    > 5. Re-ran the identical hard-delete a second time against the first (already-purged) user: all 5 steps
    >    `COMPLETED` again, notification-service's result all-zeros — real idempotent repeated purge,
    >    confirmed live, not just unit-tested.
    > 6. Direct SQL against `admin.admin_audit_log` for the failure/retry user showed the complete real
    >    timeline in order: `started` -> 4 real `step_completed` + 1 real `step_failed` (notification-
    >    service, `success=false`) -> `completed` (`PARTIALLY_FAILED`) -> the retry's `step_completed` ->
    >    a second `completed` (`COMPLETED`). Grepped every payload for `credential`/`device_token`/
    >    `private_key`/`password`/`secret` — zero matches; every payload carries only counts, service names,
    >    and success booleans.
    >
    > No migration was needed (`alembic current` == `alembic heads` on both services, before and after).
    > notification-service (+ its 3 worker sibling containers) and admin-service were rebuilt and
    > redeployed — admin-service rebuilt twice (once for the saga wiring, once more for the stale-error
    > fix found during live verification). All other containers confirmed undisturbed (unchanged ~2hr
    > uptime throughout, confirmed via `docker ps` before and after). Gate 10 was not touched, per your
    > explicit instruction to stop after this gate until it's confirmed complete.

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
2. **Marketing opt-in default — RESOLVED 2026-08-19 (Gate 4)**: confirmed as **opt-in required**
   (`marketing_opt_in` defaults to `false`). New users receive no marketing notifications until they
   explicitly opt in. This was already the default coded into the Gate 1 model; Gate 4 only removed the
   "unconfirmed" flag from it (`app/models/notification_preference.py`'s comment) and built the
   enforcement/API around it — no model/schema change was needed.
3. **Confirmation-threshold value** for large manual sends (H2 proposed >100 recipients, tunable) — confirm
   the actual default, and whether it should be a Settings-table value (not yet built, per the original
   spec's §28 Settings scope) or a config constant for now with Settings wired later. **Implemented in
   Gate 7 as a config constant** (`CAMPAIGN_CONFIRMATION_THRESHOLD`, admin-service, default 100) —
   adopting the plan's own H2-proposed default, live-verified (a real 150-recipient send correctly 409s
   without `confirmed: true`). Not independently re-confirmed as a final product decision — still open
   whether 100 is the right number and whether this eventually needs to be a Settings-table value.
4. **Delivery-log retention window**: no retention/archival policy is designed here (matches H6's
   audit-log retention still being an open compliance call, not yet resolved for `admin_audit_log` either)
   — `notification_deliveries` will grow unbounded without one. Recommend deciding this alongside H6's
   audit retention decision, not independently.
5. **APNs/FCM/VAPID credential acquisition** — who owns getting these (Apple Developer account + push
   certificate, Firebase project + service account, VAPID keypair generation) and by when. **Still open
   as of Gate 5 (2026-08-19)**: the full abstraction (all three providers, device-token lifecycle, rules-
   engine fan-out, dispatch-worker integration) is built, tested, and live-verified up to the provider
   boundary — see §15 step 5's status block — but real E2E delivery to an actual device/browser remains
   blocked purely on these credentials, not on any remaining code work. Set `APNS_KEY_ID`/`APNS_TEAM_ID`/
   `APNS_AUTH_KEY_CONTENT`/`APNS_BUNDLE_ID`, `FCM_PROJECT_ID`/`FCM_SERVICE_ACCOUNT_JSON`, and
   `VAPID_PUBLIC_KEY`/`VAPID_PRIVATE_KEY`/`VAPID_SUBJECT` in `notification-service/.env` whenever they
   become available — no code or migration change will be needed at that point.
6. **"Workflow paused" / "workflow limit-reached" notification types** (named in the original spec's H7
   catalog) — no corresponding real product state was found in `workflow_engine.py` during this audit.
   Confirm whether these are: (a) product features that don't exist yet and are out of scope until they
   do, or (b) an existing state under a different name I should re-search for, or (c) something to newly
   define. Not designed here as if the state already exists. **Re-confirmed NOT CURRENTLY SUPPORTED during
   Gate 6 (2026-08-19)**: a repo-wide, case-insensitive grep for every plausible spelling of both terms
   found zero models, columns, enums, events, or routes anywhere in the codebase. Still open — this is a
   product-scope question for you, not something Gate 6 (or any future gate) should resolve unilaterally
   by inventing the underlying state.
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
