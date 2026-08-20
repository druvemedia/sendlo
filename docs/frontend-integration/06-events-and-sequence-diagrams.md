# Event Flow & Sequence Diagrams

## 16. Event Flow

All events below travel over RabbitMQ (`sendlo.events` topic exchange), typed per
`sendlo_shared/event_bus/events.py`. **None of these are pushed to the frontend** — they are purely
backend-to-backend. They're documented here so you understand what causes the state changes your
polling (`GET /instagram/status`, `GET /automation`) will observe, and to be explicit about which
events are defined but currently unconsumed (a common source of "why didn't X update automatically"
confusion).

> **Correction**: an earlier pass over this table said several of the rows below had "nothing yet"
> consuming them, reserved for "future analytics." **`analytics-service` now exists and consumes nearly
> every event in this table** (see [Chapter 9](09-analytics-service.md)) — the rows below are updated
> accordingly. This does **not** mean the event is now frontend-observable in realtime: analytics-service
> only feeds its own hourly-aggregated `GET /api/v1/analytics/*` reporting API, never a push channel to
> the frontend — see [Chapter 9 § Data freshness](09-analytics-service.md#data-freshness).

| Event | Published by | Consumed by | Frontend-observable effect |
|---|---|---|---|
| `user.registered` | auth-service, on `register/set-password` and new-Google-account | `analytics-service` (raw event storage; feeds platform `new_users`); `notification-service`'s event consumer is also bound to this key (part of its fixed 17-key allowlist — same as `subscription.*`/`payment.*`/`trial.*`, none individually broken out in this table) but **no rule matches it today**, same no-op-until-a-rule-exists status as `auth.security_event` above | None directly-observable by the frontend — moves a platform-only, admin-facing metric on the next hourly aggregation pass |
| `user.logged_in` | auth-service, every successful login (password or Google) | `analytics-service` (raw event storage; qualifies as DAU/WAU/MAU activity) | None directly — contributes to platform-only DAU/WAU/MAU, not creator-visible |
| `auth.security_event` | auth-service, on password/email/phone change, Google link/unlink, mass session revoke, failed login | `analytics-service` (raw event storage only — not read by any metric today); **correction: `notification-service` is also bound to this routing key** (it's in the event consumer's fixed 17-key allowlist) — but **no `NotificationRule` currently matches `trigger_source: "auth.security_event"`**, so it's received and checked against rules, then discarded as a no-op today. Creating a matching rule via the Super Admin notification panel (`admin-service/app/api/v1/notifications.py`, see the admin-frontend-integration handbook's Chapter 6) would make it fire with zero code changes | None directly — a best-effort **email** is sent by auth-service itself alongside most of these (a separate, synchronous side effect, not via this event) |
| `capability.changed` | auth-service, whenever email/phone verification or credential state changes | automation-service's `capability_cache_consumer` (writes Redis) | Makes `/automation/*`'s capability gate reflect the change — practically instantly, since the consumer just writes a Redis key |
| `instagram_status.changed` | instagram-service, on connect/disconnect | automation-service's `capability_cache_consumer` (writes Redis); `analytics-service` (raw event storage only) | Same automation-gate effect as above; also stored for analytics but not read by any metric today |
| `instagram_account.connected` | instagram-service, once OAuth completes | `analytics-service` (raw event storage; feeds platform `new_instagram_connections`) | None directly — moves a platform-only metric on the next hourly aggregation pass |
| `comment.received` | webhook-service's `outbox_worker` (not the webhook route itself) | automation-service's `comment_consumer`; `analytics-service` (raw event storage only — not read by any metric today, see [Chapter 9](09-analytics-service.md)) | Eventually causes an `Automation`'s implicit "last triggered" behavior (not exposed via any field today — see [Data Models](03-data-models-and-types.md#automation), there's no `last_triggered_at` on `AutomationResponse`) |
| `automation.matched` | automation-service's `comment_consumer`, unless `dry_run=true` | instagram-service's `automation_matched_consumer`; `analytics-service` (feeds `automation_executions` — both creator's `GET /engagement`/`/automation`/`/conversions` and platform metrics); `usage-service`'s `usage_event_consumer` (feeds `automation_runs` — every non-dry-run event counts, regardless of what happens to it afterward) | Eventually results in a DM being sent — not observable by the frontend in realtime today (no delivery-log endpoint, see [Data Models § MessageDelivery](03-data-models-and-types.md#messagedelivery--internal-only-no-api-exposure)); the count itself surfaces on the analytics dashboard after the next hourly aggregation pass, and on `GET /usage` (usage-service) once the ledger consumer processes it |
| `dm.sent` | instagram-service's `DeliveryManager`, after a Meta send attempt (success or permanent failure) | `analytics-service` (feeds `messages_sent` — both creator's `GET /messaging` and platform metrics, only when `success: true`); `usage-service`'s `usage_event_consumer` (feeds `monthly_dm`/`monthly_messages`, only when `success: true` — a failed attempt already had its enforcement-time Redis reservation released, so it's never double-recorded here) | None in realtime — the Messages Sent KPI on the analytics dashboard updates on the next hourly aggregation pass, not immediately. **Note**: `dm.sent`/`automation.matched` also drive *live* plan-limit enforcement (`sendlo_shared.usage.check_and_consume`, called synchronously by instagram-service/automation-service **before** the event is even published) — this ledger-consumer path is purely the durable read-side record `GET /usage` reads back, not the enforcement itself. See [Chapter 10](10-usage-service.md). |
| `instagram_message.received` | webhook-service's `outbox_worker`, on an inbound DM from a fan | instagram-service's `workflow_interaction_consumer` (resumes any `WorkflowExecution` `WAITING` on a `WAIT_FOR_MESSAGE`/`FOLLOW_GATE` step from that sender — see [`WORKFLOW_ENGINE_INTEGRATION.md` §5](../WORKFLOW_ENGINE_INTEGRATION.md#wait_for_message)); `analytics-service` (raw event storage only) | The mechanism behind a workflow "waking up" after a fan replies — not independently observable by the frontend; only visible indirectly via the automation's `GET /automation/{id}/workflow` state changing on a later poll, or (once matched/resumed) the downstream effects of whatever step runs next |
| `instagram_postback.received` | webhook-service's `outbox_worker`, on a button tap (a `SEND_DM`/`FOLLOW_GATE` step's Button Template) | Same `workflow_interaction_consumer` as above — adapted into the same `InteractionSignal` as a typed message, correlated the same way; `analytics-service` (raw event storage only) | Same as `instagram_message.received` above. A `FOLLOW_GATE` step's Confirm tap and "I'm Following" tap are both this event, not a special case — see [`WORKFLOW_ENGINE_INTEGRATION.md`'s FOLLOW_GATE section](../WORKFLOW_ENGINE_INTEGRATION.md#follow_gate--a-plan-gated-feature-not-an-environment-flag) |
| `workflow.published` | automation-service's `WorkflowService`, on `POST /automation/{id}/workflow` | instagram-service's `workflow_definition_consumer` (caches the new/updated step definitions so the execution engine has them); `analytics-service` (raw event storage only) | Makes the just-published workflow version actually executable — there's a small, uncharacterized propagation delay between the `201` your `POST` receives and this cache landing; not something the frontend needs to poll for, but worth knowing about if a *very* fast first comment somehow arrives before the cache is warm |
| `workflow_step.started` / `workflow_step.completed` / `workflow_step.failed` | instagram-service's `WorkflowEngine`, as each step of a `WorkflowExecution` runs | `analytics-service` (feeds `messages_sent` on a `completed` `SEND_DM` step — see [Chapter 9](09-analytics-service.md)); **`notification-service`'s event consumer, `workflow_step.failed` only** — matches the real seeded `workflow_failed` rule and sends the creator a real EMAIL + IN_APP + PUSH notification (per-device fan-out for PUSH), subject to their own preferences (MANDATORY tier — never suppressed). Live-verified end-to-end, see [Chapter 11](11-notification-service.md). `workflow_step.started`/`.completed` have no notification rule and are not otherwise consumed by notification-service | **No creator-facing execution history/log endpoint exists** — `instagram.workflow_executions`/`workflow_execution_steps` are real, fully tracked tables, but no endpoint exposes them (see [`WORKFLOW_ENGINE_INTEGRATION.md` §11](../WORKFLOW_ENGINE_INTEGRATION.md#11-what-is-genuinely-not-implemented-dont-build-against-these)). **Correction: a workflow failure IS now frontend-observable** — not as a queryable execution log, but as a real notification (email + in-app feed item, see [Chapter 11](11-notification-service.md)) the instant it happens. |
| `workflow.completed` | instagram-service's `WorkflowEngine`, when a `WorkflowExecution` reaches a terminal `COMPLETED`/`FAILED` state | `analytics-service` (feeds `workflow_completions`/`workflow_failures`) | Same "not observable" caveat as the step events above — the completion count surfaces on the analytics dashboard after the next hourly aggregation pass, never in realtime |
| `public_reply.sent` | instagram-service's `PublicReplyExecutor`, after a `PUBLIC_REPLY` step's Meta API call (success or permanent failure) | `usage-service`'s `usage_event_consumer` (feeds `monthly_comments`/`monthly_messages`, only when `success: true`, same "release on failure, never double-recorded" rule as `dm.sent`) | None in realtime, same pattern as `dm.sent` — also drives *live* plan-limit enforcement synchronously before publish, see [Chapter 10](10-usage-service.md) |
| `link.clicked` | *nothing publishes this today* | *nothing consumes this* | Fully reserved for a future click-tracking feature; the type exists, nothing produces or reads it. **Not the same thing as analytics-service's `/conversions` endpoint**, which reports a shallower automation-triggered → message-sent funnel with no click-level step. |

Also consumed by `analytics-service` (not shown as separate rows above; see
[Chapter 9](09-analytics-service.md) for the full list): `instagram_account.profile_snapshot`
(feeds `followers_count`/`media_count`), every `payment.*`/`subscription.*`/`trial.*` event (feeds
platform-only MRR/ARR/churn metrics — never a creator-visible number).

**Key takeaway for frontend engineers**: `analytics-service` consuming an event only means it becomes
part of a **daily-aggregated, backend-internal reporting number** — it is still never pushed to the
frontend directly, and it can still take up to ~1 hour (next aggregation pass) to appear in
`GET /api/v1/analytics/*`. Do not assume a notification or a realtime UI update firing just because an
event now has an analytics consumer; check [Chapter 9](09-analytics-service.md) for exactly which metric
(if any) a given event feeds, and its update frequency.

## 17. Complete Sequence Diagrams

### 17.1 Login (password)

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    participant DB as Postgres (auth schema)
    participant Redis
    participant MQ as RabbitMQ

    FE->>Auth: POST /login {identifier, password, device_id, device_name}
    Auth->>DB: count recent failed attempts for identifier (15 min window)
    alt >= 10 failures
        Auth-->>FE: 429 Too many failed login attempts
    else
        Auth->>DB: lookup user by email/phone
        alt not found, inactive, or wrong password
            Auth->>DB: record failed login_attempt
            Auth-->>FE: 401 Invalid credentials
        else valid
            Auth->>DB: record successful login_attempt
            Auth->>MQ: publish CapabilityChangedEvent
            Auth->>DB: create sessions row (refresh_token_hash, device metadata)
            Auth->>MQ: publish UserLoggedInEvent
            Auth-->>FE: 200 {access_token, refresh_token, expires_in}
        end
    end
```

### 17.2 Registration (OTP-first, dual-identifier) — condensed

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    participant Redis
    participant Ext as SMTP / MSG91

    FE->>Auth: POST /register/start {name, email XOR phone}
    Auth->>Redis: store registration session (signed id)
    Auth->>Ext: send OTP
    Auth-->>FE: 201 {registration_id, next_step: verify_otp}

    FE->>Auth: POST /register/verify-otp {registration_id, channel, code}
    Auth->>Redis: verify code hash, mark channel verified
    Auth-->>FE: 200 {next_step}

    opt second identifier still missing
        FE->>Auth: POST /register/add-identifier {registration_id, the other of email/phone}
        Auth->>Ext: send OTP to new identifier
        FE->>Auth: POST /register/verify-otp {...}
        Auth-->>FE: 200 {next_step: set_password}
    end

    FE->>Auth: POST /register/set-password {registration_id, password}
    Auth->>Auth: create auth.users row
    Auth->>Redis: delete registration session
    Note over Auth: publishes UserRegisteredEvent, CapabilityChangedEvent,<br/>then immediately logs in (creates sessions row, publishes UserLoggedInEvent)
    Auth-->>FE: 201 {access_token, refresh_token, expires_in}
```

### 17.3 OTP verification detail (shared by registration, password reset, email/phone change)

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    participant Redis

    FE->>Auth: POST .../verify(-otp) {..., code}
    Auth->>Redis: GET otp:{channel}:{identifier}
    alt key missing (expired or never requested)
        Auth-->>FE: 401 Code expired or not found
    else attempts >= OTP_MAX_ATTEMPTS
        Auth->>Redis: DELETE otp key
        Auth-->>FE: 429 Too many incorrect attempts; request a new code
    else hash mismatch
        Auth->>Redis: increment attempts, re-store with same TTL
        Auth-->>FE: 401 Incorrect code
    else match
        Auth->>Redis: DELETE otp key
        Auth-->>FE: 200 (caller-specific success payload)
    end
```

### 17.4 Google Sign-In

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Google
    participant Auth as auth-service
    participant DB as Postgres (auth schema)

    FE->>Google: redirect user, obtain authorization code
    FE->>Auth: POST /google/callback {code, redirect_uri}
    Auth->>Google: exchange code for id_token (server-side, with client_secret)
    Google-->>Auth: id_token
    Auth->>Google: fetch JWKS, verify signature/aud/iss
    Auth->>DB: lookup user by google `sub`
    alt found
        Auth->>Auth: login directly
    else email matches an existing verified account
        Auth->>DB: link google_id to that account
        Note over Auth: publishes AuthSecurityEvent(GOOGLE_LINKED), sends best-effort email
    else email matches an existing UNVERIFIED account
        Auth-->>FE: 409 Conflict — account exists but not verified
    else no match at all
        Auth->>DB: create new verified (per Google's email_verified claim) user, no phone/password
        Note over Auth: publishes UserRegisteredEvent
    end
    Auth->>DB: create sessions row (login_method=GOOGLE)
    Note over Auth: publishes CapabilityChangedEvent, UserLoggedInEvent
    Auth-->>FE: 200 {access_token, refresh_token, expires_in}
```

### 17.5 Refresh token rotation & reuse detection

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auth as auth-service
    participant DB as Postgres (auth schema)

    FE->>Auth: POST /refresh {refresh_token}
    Auth->>Auth: decode JWT (type must be "refresh", must carry sid)
    Auth->>DB: load sessions row by id (sid)
    alt session revoked or missing
        Auth-->>FE: 401 Session has been revoked
    else presented token hash != stored hash
        Auth->>DB: revoke session immediately
        Auth-->>FE: 401 Refresh token reuse detected; session revoked
    else token expired (server-side expires_at)
        Auth-->>FE: 401 Refresh token has expired
    else valid
        Auth->>DB: rotate refresh_token_hash + expires_at in place (same session id)
        Auth-->>FE: 200 {access_token, refresh_token, expires_in}
    end
```

### 17.6 Instagram OAuth connect

> Uses Instagram Login (Business Login for Instagram) — the authorizing account IS the connected
> account, no Facebook Page picker step. `GET /oauth/callback` is hit by **Meta's** redirect, not by
> the frontend — the frontend never calls it; it only ever sees the 302 it issues afterward.

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant IG as instagram-service
    participant Meta
    participant DB as Postgres (instagram schema)
    participant Redis
    participant MQ as RabbitMQ

    FE->>IG: POST /oauth/connect {platform} (authenticated)
    IG->>DB: create oauth_states row (CSRF state + platform, TTL 10 min)
    IG-->>FE: 200 {authorization_url}
    FE->>Meta: full-page redirect / system browser to authorization_url

    Meta-->>IG: redirect (browser-mediated) to META_REDIRECT_URI?code=...&state=...
    IG->>DB: validate + burn oauth_states row
    IG->>Meta: exchange code -> short-lived token -> long-lived token
    IG->>Meta: get account details (username/account_type/etc, own token)
    IG->>DB: upsert instagram_accounts row (access_token encrypted at rest)
    IG->>Meta: subscribe account webhooks
    IG->>Redis: cache instagram_user_id -> account mapping
    Note over IG: publishes InstagramStatusChangedEvent, InstagramAccountConnectedEvent
    IG-->>FE: 302 to platform's configured redirect URL, ?instagram=connected|failed&reason=...
    FE->>IG: GET /instagram/status (to render real state — no OAuth data in the redirect)
```

### 17.7 Comment → automation match → DM send (fully asynchronous, backend-internal)

```mermaid
sequenceDiagram
    participant Meta
    participant WH as webhook-service
    participant MQ as RabbitMQ
    participant Auto as automation-service
    participant IG as instagram-service
    participant Redis

    Meta->>WH: POST /webhook/meta {comment payload}
    WH->>WH: verify X-Hub-Signature-256
    WH->>WH: store webhook.events row (PENDING), Redis idempotency lock
    WH-->>Meta: 200 ok (fast, no matching/sending happens inline)

    Note over WH: outbox_worker polls PENDING rows
    WH->>Redis: resolve facebook_page_id -> instagram_account_id (cache written by instagram-service)
    WH->>MQ: publish CommentReceivedEvent
    WH->>WH: mark event PUBLISHED

    MQ->>Auto: comment_consumer receives CommentReceivedEvent
    Auto->>Auto: find highest-priority matching enabled automation
    alt no match
        Auto->>Auto: log automation.no_match, stop
    else matched but on cooldown / trigger-limit exceeded / disabled
        Auto->>Auto: log suppressed outcome, stop (NOT an error, NOT dead-lettered)
    else matched and eligible
        Auto->>Auto: render {{placeholders}} in message_template
        alt dry_run = true
            Auto->>Auto: log automation.matched.dry_run — publishes NOTHING
        else
            Auto->>MQ: publish AutomationMatchedEvent
        end
        Auto->>Redis: start cooldown, increment trigger counter (only after successful publish/dry-run)
    end

    MQ->>IG: automation_matched_consumer receives AutomationMatchedEvent
    IG->>IG: create message_deliveries row (PENDING), idempotent on event_id

    Note over IG: dm_delivery_worker polls PENDING rows
    IG->>IG: check Meta messaging-window eligibility (24h default)
    IG->>Redis: check 3-tier rate limit (app / page / creator)
    alt outside eligibility window, account disconnected, or max attempts exhausted
        IG->>IG: mark FAILED
        IG->>MQ: publish DMSentEvent(success=false)
    else rate limited
        IG->>IG: schedule retry with exponential backoff
    else
        IG->>Meta: send DM via Graph API
        IG->>IG: mark SENT
        IG->>MQ: publish DMSentEvent(success=true)
    end
```

> There is **no synchronous `POST /send-dm` call** in this pipeline, despite what
> `docs/architecture.md`'s original sketch describes — see
> [§00 §3.2](00-overview.md#32-instagram-service) for that discrepancy. The frontend cannot trigger or
> observe any single step of this pipeline directly except by polling `GET /automation` (to see if
> `enabled`/`dry_run` changed) — there is no delivery-status endpoint today.

### 17.8 Capability gate check (every `/automation/*` request)

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant Auto as automation-service
    participant Redis

    FE->>Auto: any /automation/* request, Bearer token
    Auto->>Auto: decode JWT -> user_id
    Auto->>Redis: GET capability:{user_id}
    alt missing (fail closed)
        Auto-->>FE: 403 EMAIL_NOT_VERIFIED (treated as all-false)
    else email_verified=false
        Auto-->>FE: 403 EMAIL_NOT_VERIFIED
    else phone_verified=false
        Auto-->>FE: 403 PHONE_NOT_VERIFIED
    else has_credential=false
        Auto-->>FE: 403 PASSWORD_NOT_SET
    else (REQUIRE_INSTAGRAM_CONNECTION=true) Redis GET instagram_status:{user_id} missing or connected=false
        Auto-->>FE: 403 INSTAGRAM_NOT_CONNECTED
    else token_expired=true
        Auto-->>FE: 403 INSTAGRAM_RECONNECT_REQUIRED
    else all pass
        Auto->>Auto: proceed to route handler
    end
```

### 17.9 Not applicable to this backend

The following diagrams were requested in a generic product brief but have no corresponding
implementation to diagram accurately — see the cited sections for what *does* exist instead:

- **Media upload** — not implemented ([§8](05-errors-realtime-pagination-uploads.md#8-file-upload)).
- **Payment** — not implemented ([§00 §3.6](00-overview.md#36-services-requested-in-the-original-brief-that-do-not-exist-in-this-backend)).
- **Creator verification** (KYC/verified-badge) — not implemented; only email/phone OTP verification
  exists, already diagrammed in §17.3.
