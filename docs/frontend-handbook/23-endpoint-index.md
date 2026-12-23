# 23. Endpoint Index (generated)

> **Updated 2026-12-15:** the auth-service and admin sign-in rows below were replaced by hand from the services' OpenAPI
> schema after passwords were removed. The rest is still the 2026-10-12 snapshot. Routes added in between by other work are
> **not** in these tables: Sign in with Apple ([integration 01 §4A](../frontend-integration/01-authentication.md#4a-sign-in-with-apple-native-ios))
> and account deletion ([integration 15](../frontend-integration/15-account-deletion.md)), and business analytics
> ([integration 16](../frontend-integration/16-business-analytics.md)).

> **Regenerated 2026-10-12 from `main` @ `ee0f90d`** (SENDLO-BACKEND-DOC-AUDIT-1). Previous snapshot:
> 2026-10-04 @ `ce3da4a`. Every row comes from the service's own registered FastAPI routes
> (`app.main:app` imported per service with no lifespan, so no database, broker or external API is
> contacted) cross-checked against `app.openapi()`, which matched the registered HTTP operations 1:1, plus
> the one WebSocket route (`whatsapp-service/app/api/v1/realtime.py`), which OpenAPI doesn't list. No
> path was written by hand. "Purpose" is the OpenAPI operation summary (derived from the handler name).
> **Auth** comes from the dependencies resolved on the route plus its path family. **Routed** means a
> matching location exists in `infra/nginx/conf.d/sendlo.conf`'s active server block.
>
> **Delta since `ce3da4a`:** +19 `gmb-service` creator routes (GMB-12I-1 post verification, GMB-AUDIT-1/4
> audits + PDF report, GMB-AUDIT-5 Action Center + recurring audit schedules). No route was removed or
> changed path. Method and counting rules are in
> [`docs/audits/backend-documentation-coverage.md`](../audits/backend-documentation-coverage.md) §3.
>
> Production base URL: `https://api.sendlo.app` (verified live 2026-10-03, see [Chapter 3](03-environment-setup.md);
> not re-probed in the 2026-10-12 audit, which was repository-only).
>
> To regenerate after backend changes: import each service's `app.main:app`, walk `app.routes` (FastAPI
> ≥0.13x wraps included routers lazily — walk `_IncludedRouter.effective_candidates()`), and classify paths
> exactly as described in §0. Re-run it whenever a router changes; this file is a snapshot, not a live view.

## 0. Categories and counts

| Category | Who may call it | Count |
|---|---|---|
| [1. Creator endpoints](#1-creator-endpoints-mobile-and-web) | Signed-in creator apps (**mobile and web**), Bearer JWT unless noted | 217 |
| [2. Public web-only endpoints](#2-public-web-only-endpoints) | Browsers only: the anonymous customer collector, and OAuth redirect targets | 20 |
| [3. Admin-only endpoints](#3-admin-only-endpoints) | Super Admin console (admin JWT + RBAC) — **never** the creator app | 118 |
| [4. Internal endpoints](#4-internal-endpoints) | Service-to-service only; **not routed by Nginx** | 110 |
| [5. Webhooks](#5-webhooks) | Meta / Razorpay only | 4 |
| [6. Ops](#6-ops) | Monitoring | 1 |
| **Total** | | **468** |

Each service also exposes an unversioned `GET /health`, routed publicly as `/{service}/health` (not listed below).
whatsapp-service also has `GET /health/live` and `GET /health/ready`, which Nginx does not route.

**Mobile vs web inside §1.** The backend doesn't distinguish platforms. Every §1 route works from a mobile
client. One product-level note applies: the **Review Collector console** (`/review/*`) is specified for the
web dashboard, and mobile scope is undecided ([I-13](../frontend-integration/13-review-collector.md)).
Platform-specific *values* exist in a few bodies, e.g. `platform: ios|android|web` on OAuth connect and
analytics events.

## 1. Creator endpoints (mobile and web)

### auth-service (34, of which 5 answer 410)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| POST | `/api/v1/auth/email/change/start` | Bearer JWT | Change Email Start | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/email/change/verify` | Bearer JWT | Change Email Verify | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/google/callback` | None | Google Callback | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/google/unlink` | Bearer JWT | Google Unlink | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/login` | None | **Removed: answers 410** | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/login/otp/request` | None | Send a sign-in code | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/login/otp/verify` | None | Sign in with the code | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| GET | `/api/v1/auth/login-history` | Bearer JWT | Login History | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/logout` | Bearer JWT | Logout | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/auth/me` | Bearer JWT | Me | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| PATCH | `/api/v1/auth/me` | Bearer JWT | Update Profile | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| DELETE | `/api/v1/auth/me/avatar` | Bearer JWT | Delete Avatar | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/me/avatar` | Bearer JWT | Upload Avatar | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/password/change` | None | **Removed: answers 410** | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/password/forgot` | None | **Removed: answers 410** | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/password/reset` | None | **Removed: answers 410** | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/phone/change/start` | Bearer JWT | Change Phone Start | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/phone/change/verify` | Bearer JWT | Change Phone Verify | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/phone/start` | None | Send a code to sign in or sign up | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/phone/verify` | None | Sign in, or create the account, with the code | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/recovery/phone/request` | None | Recovery: send a code to the new number | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/recovery/phone/verify` | None | Recovery: set the number and sign in | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/recovery/request` | None | Recovery: send a code to the email | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/recovery/verify` | None | Recovery: check the email code | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/refresh` | None | Refresh | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/register/add-identifier` | None | Register Add Identifier | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/register/resend-otp` | None | Register Resend Otp | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/register/complete` | None | Create the account and sign in | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/register/set-password` | None | **Removed: answers 410** | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |
| POST | `/api/v1/auth/register/start` | None | Register Start | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/register/verify-otp` | None | Register Verify Otp | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/auth/sessions` | Bearer JWT | List Sessions | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/sessions/revoke-all` | Bearer JWT | Revoke All Sessions | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/auth/step-up/request` | Bearer JWT | Send a code to confirm a sensitive action | [I-1](../frontend-integration/01-authentication.md) · [I-2](../frontend-integration/02-api-reference.md) |

### instagram-service (8)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/accounts` | Bearer JWT | List Accounts | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/accounts/{account_id}/disconnect` | Bearer JWT | Disconnect | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/accounts/{account_id}/media` | Bearer JWT | List Media | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/accounts/{account_id}/media/sync` | Bearer JWT | Sync Media | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/accounts/{account_id}/refresh-profile` | Bearer JWT | Refresh Profile | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/instagram/status` | Bearer JWT | Instagram Status | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/media/{media_id}` | Bearer JWT | Get Media | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/oauth/connect` | Bearer JWT | Connect | [Ch5](05-api-integration-guide.md) |

### automation-service (16)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/automation` | Bearer JWT | List Automations | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/automation` | Bearer JWT | Create Automation | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/automation/builder/options` | Bearer JWT | Get Builder Options | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/automation/media-status` | Bearer JWT | Get Media Status | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/automation/test` | Bearer JWT | Test Automation | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/automation/workflow/analyze` | Bearer JWT | Analyze Workflow | [Ch5](05-api-integration-guide.md) |
| DELETE | `/api/v1/automation/{automation_id}` | Bearer JWT | Delete Automation | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/automation/{automation_id}` | Bearer JWT | Get Automation | [Ch5](05-api-integration-guide.md) |
| PATCH | `/api/v1/automation/{automation_id}` | Bearer JWT | Update Automation | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/automation/{automation_id}/workflow` | Bearer JWT | Get Active Workflow | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/automation/{automation_id}/workflow` | Bearer JWT | Publish Workflow | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/message-templates` | Bearer JWT | List Templates | [Ch5](05-api-integration-guide.md) |
| POST | `/api/v1/message-templates` | Bearer JWT | Create Template | [Ch5](05-api-integration-guide.md) |
| DELETE | `/api/v1/message-templates/{template_id}` | Bearer JWT | Delete Template | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/message-templates/{template_id}` | Bearer JWT | Get Template | [Ch5](05-api-integration-guide.md) |
| PATCH | `/api/v1/message-templates/{template_id}` | Bearer JWT | Update Template | [Ch5](05-api-integration-guide.md) |

### payment-service (16)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/billing/status` | Bearer JWT | Get Billing Status | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/checkout/order` | Bearer JWT | Create Checkout Order | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/checkout/session/{session_id}` | Bearer JWT | Get Checkout Session | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/checkout/verify` | Bearer JWT | Verify Checkout | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/invoices` | Bearer JWT | List Invoices | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/payments` | Bearer JWT | List Payments | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/payments/{payment_id}` | Bearer JWT | Get Payment | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/payments/{payment_id}/retry` | Bearer JWT | Retry Payment | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/plans` | Bearer JWT | List Plans | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/plans/current` | Bearer JWT | Get Current Plan | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/plans/{plan_id}` | Bearer JWT | Get Plan | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/subscription` | Bearer JWT | Get Subscription | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/subscription/cancel` | Bearer JWT | Cancel Subscription | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/subscription/change-plan` | Bearer JWT | Change Plan | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/subscription/manual-renew` | Bearer JWT | Manual Renew Subscription | [I-8](../frontend-integration/08-payment-service.md) |
| POST | `/api/v1/subscription/resume` | Bearer JWT | Resume Subscription | [I-8](../frontend-integration/08-payment-service.md) |

### analytics-service (9)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/analytics/automation` | Bearer JWT | Get Automation | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/content` | Bearer JWT | Get Content | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/conversions` | Bearer JWT | Get Conversions | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/engagement` | Bearer JWT | Get Engagement | [I-9](../frontend-integration/09-analytics-service.md) |
| POST | `/api/v1/analytics/events` | Bearer JWT | Post Events | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/followers` | Bearer JWT | Get Followers | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/messaging` | Bearer JWT | Get Messaging | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/metric-definitions` | Bearer JWT | Get Metric Definitions | [I-9](../frontend-integration/09-analytics-service.md) |
| GET | `/api/v1/analytics/overview` | Bearer JWT | Get Overview | [I-9](../frontend-integration/09-analytics-service.md) |

### usage-service (2)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/usage` | Bearer JWT | Get Usage Summary | [I-10](../frontend-integration/10-usage-service.md) |
| GET | `/api/v1/usage/{metric}` | Bearer JWT | Get Usage Metric | [I-10](../frontend-integration/10-usage-service.md) |

### notification-service (11)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/notifications` | Bearer JWT | List Notifications | [I-11](../frontend-integration/11-notification-service.md) |
| POST | `/api/v1/notifications/device-tokens` | Bearer JWT | Register Device Token | [I-11](../frontend-integration/11-notification-service.md) |
| DELETE | `/api/v1/notifications/device-tokens/{device_token_id}` | Bearer JWT | Unregister Device Token | [I-11](../frontend-integration/11-notification-service.md) |
| GET | `/api/v1/notifications/preferences` | Bearer JWT | Get Preferences | [I-11](../frontend-integration/11-notification-service.md) |
| PATCH | `/api/v1/notifications/preferences` | Bearer JWT | Update Preferences | [I-11](../frontend-integration/11-notification-service.md) |
| POST | `/api/v1/notifications/read-all` | Bearer JWT | Mark All Read | [I-11](../frontend-integration/11-notification-service.md) |
| POST | `/api/v1/notifications/realtime/ticket` | Bearer JWT | Mint Realtime Ticket (404 while `NOTIFICATIONS_REALTIME_ENABLED` is off) | [I-11](../frontend-integration/11-notification-service.md) |
| WEBSOCKET | `/api/v1/notifications/realtime/stream` | Single-use ticket | In-app notification signal stream (single-use `?ticket=`; off by default) | [I-11](../frontend-integration/11-notification-service.md) |
| GET | `/api/v1/notifications/unread-count` | Bearer JWT | Get Unread Count | [I-11](../frontend-integration/11-notification-service.md) |
| GET | `/api/v1/notifications/{notification_id}` | Bearer JWT | Get Notification | [I-11](../frontend-integration/11-notification-service.md) |
| POST | `/api/v1/notifications/{notification_id}/read` | Bearer JWT | Mark Read | [I-11](../frontend-integration/11-notification-service.md) |

### gmb-service (71)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/gmb/accounts` | Bearer JWT | List Accounts | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/accounts/{account_id}/disconnect` | Bearer JWT | Disconnect | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/accounts/{account_id}/locations` | Bearer JWT | List Locations | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/actions` | Bearer JWT | List Actions | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/actions/summary` | Bearer JWT | Action Summary | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/actions/{action_id}` | Bearer JWT | Get Action | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PATCH | `/api/v1/gmb/actions/{action_id}` | Bearer JWT | Update Action | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audit-schedules/options` | Bearer JWT | Get Schedule Options | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/audit-schedules/{schedule_id}` | Bearer JWT | Cancel Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audit-schedules/{schedule_id}` | Bearer JWT | Get Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/audit-schedules/{schedule_id}` | Bearer JWT | Update Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/audit-schedules/{schedule_id}/pause` | Bearer JWT | Pause Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/audit-schedules/{schedule_id}/resume` | Bearer JWT | Resume Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audits` | Bearer JWT | List Audits | [GMB audit §8](../GMB_AUDIT_ARCHITECTURE.md#8-api) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/audits` | Bearer JWT | Create Audit | [GMB audit §8](../GMB_AUDIT_ARCHITECTURE.md#8-api) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audits/{audit_id}` | Bearer JWT | Get Audit | [GMB audit §8](../GMB_AUDIT_ARCHITECTURE.md#8-api) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audits/{audit_id}/findings` | Bearer JWT | Get Audit Findings | [GMB audit §8](../GMB_AUDIT_ARCHITECTURE.md#8-api) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/audits/{audit_id}/report.pdf` | Bearer JWT | Download Audit Report | [GMB audit §8](../GMB_AUDIT_ARCHITECTURE.md#8-api) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/audit-schedule` | Bearer JWT | Get Location Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/audit-schedule` | Bearer JWT | Create Schedule | [GMB audit §12](../GMB_AUDIT_ARCHITECTURE.md#12-action-center-and-recurring-audits-gmb-audit-5) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/automation` | Bearer JWT | Get Automation Settings | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/locations/{location_id}/automation` | Bearer JWT | Update Automation Settings | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/automation/consent` | Bearer JWT | Grant Automation Consent | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/automation/consent/revoke` | Bearer JWT | Revoke Automation Consent | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/automation/posts` | Bearer JWT | Get Post Automation | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/locations/{location_id}/automation/posts` | Bearer JWT | Set Post Automation Mode | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/automation/posts/consent` | Bearer JWT | Grant Post Automation Consent | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/automation/posts/consent/revoke` | Bearer JWT | Revoke Post Automation Consent | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/context` | Bearer JWT | Get Context | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/locations/{location_id}/context` | Bearer JWT | Upsert Context | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/disable` | Bearer JWT | Disable Location | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/enable` | Bearer JWT | Enable Location | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/locations/{location_id}/logo` | Bearer JWT | Delete Logo | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/logo` | Bearer JWT | Get Logo | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/logo` | Bearer JWT | Upload Logo | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/owner-services` | Bearer JWT | Create Owner Services | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/post-series` | Bearer JWT | List Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/post-series` | Bearer JWT | Create Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/posts` | Bearer JWT | List Posts | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/posts/generate` | Bearer JWT | Generate Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/reviews` | Bearer JWT | List Reviews | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/locations/{location_id}/services` | Bearer JWT | Get Services | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/locations/{location_id}/sync` | Bearer JWT | Request Sync | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/oauth/connect` | Bearer JWT | Connect | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/owner-services/{owner_service_id}` | Bearer JWT | Delete Owner Service | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PATCH | `/api/v1/gmb/owner-services/{owner_service_id}` | Bearer JWT | Update Owner Service | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/post-series/{series_id}` | Bearer JWT | Cancel Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/post-series/{series_id}` | Bearer JWT | Get Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/post-series/{series_id}` | Bearer JWT | Update Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/post-series/{series_id}/occurrences` | Bearer JWT | List Occurrences | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/post-series/{series_id}/occurrences/{occurrence_id}/skip` | Bearer JWT | Skip Occurrence | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/post-series/{series_id}/pause` | Bearer JWT | Pause Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/post-series/{series_id}/resume` | Bearer JWT | Resume Series | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/posts/{post_id}` | Bearer JWT | Get Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/posts/{post_id}` | Bearer JWT | Edit Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/approve` | Bearer JWT | Approve Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/posts/{post_id}/google` | Bearer JWT | Unpublish Post From Google | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/google-update` | Bearer JWT | Update Post On Google | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/mark-not-published` | Bearer JWT | Mark Post Not Published | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/publish` | Bearer JWT | Publish Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| DELETE | `/api/v1/gmb/posts/{post_id}/schedule` | Bearer JWT | Cancel Post Schedule | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/schedule` | Bearer JWT | Schedule Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/posts/{post_id}/schedule` | Bearer JWT | Reschedule Post | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/posts/{post_id}/verify-publication` | Bearer JWT | Verify Post Publication | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/reviews/{review_id}` | Bearer JWT | Get Review | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/gmb/reviews/{review_id}/reply` | Bearer JWT | Get Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/reviews/{review_id}/reply` | Bearer JWT | Generate Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| PUT | `/api/v1/gmb/reviews/{review_id}/reply` | Bearer JWT | Edit Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/reviews/{review_id}/reply/approve` | Bearer JWT | Approve Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/reviews/{review_id}/reply/publish` | Bearer JWT | Publish Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| POST | `/api/v1/gmb/reviews/{review_id}/reply/regenerate` | Bearer JWT | Regenerate Reply | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |

### whatsapp-service (12)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/whatsapp/accounts` | Bearer JWT | List Accounts | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/accounts/connect` | Bearer JWT | Connect | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/accounts/{account_id}/disconnect` | Bearer JWT | Disconnect | [I-12](../frontend-integration/12-whatsapp-service.md) |
| GET | `/api/v1/whatsapp/accounts/{account_id}/health` | Bearer JWT | Get Account Health | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/accounts/{account_id}/health/recheck` | Bearer JWT | Recheck Account Health | [I-12](../frontend-integration/12-whatsapp-service.md) |
| GET | `/api/v1/whatsapp/conversations` | Bearer JWT | List Conversations | [I-12](../frontend-integration/12-whatsapp-service.md) |
| GET | `/api/v1/whatsapp/conversations/{conversation_id}/messages` | Bearer JWT | List Conversation Messages | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/conversations/{conversation_id}/messages` | Bearer JWT | Send Conversation Message | [I-12](../frontend-integration/12-whatsapp-service.md) |
| GET | `/api/v1/whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}` | Bearer JWT | Get Outbound Send Status | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/conversations/{conversation_id}/read` | Bearer JWT | Mark Conversation Read | [I-12](../frontend-integration/12-whatsapp-service.md) |
| WEBSOCKET | `/api/v1/whatsapp/realtime/stream` | Single-use ticket | Realtime notification stream (single-use `?ticket=`) | [I-12](../frontend-integration/12-whatsapp-service.md) |
| POST | `/api/v1/whatsapp/realtime/ticket` | Bearer JWT | Mint Realtime Ticket | [I-12](../frontend-integration/12-whatsapp-service.md) |

### review-service (42)

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/review/analytics/campaigns` | Bearer JWT | Campaigns | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/analytics/funnel` | Bearer JWT | Funnel | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/analytics/overview` | Bearer JWT | Overview | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/analytics/ratings` | Bearer JWT | Ratings | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/analytics/services` | Bearer JWT | Services | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/analytics/timeseries` | Bearer JWT | Timeseries | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses` | Bearer JWT | List Businesses | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses` | Bearer JWT | Create Business | [I-13](../frontend-integration/13-review-collector.md) |
| DELETE | `/api/v1/review/businesses/{business_id}` | Bearer JWT | Delete Business | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}` | Bearer JWT | Get Business | [I-13](../frontend-integration/13-review-collector.md) |
| PATCH | `/api/v1/review/businesses/{business_id}` | Bearer JWT | Update Business | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/context` | Bearer JWT | Get Context | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/context` | Bearer JWT | Create Context Version | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/context/{version_id}/activate` | Bearer JWT | Activate Context Version | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/locations` | Bearer JWT | List Locations | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/locations` | Bearer JWT | Create Location | [I-13](../frontend-integration/13-review-collector.md) |
| DELETE | `/api/v1/review/businesses/{business_id}/logo` | Bearer JWT | Delete Business Logo | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/logo` | Bearer JWT | Upload Business Logo | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/services` | Bearer JWT | List Business Services | [I-13](../frontend-integration/13-review-collector.md) |
| PUT | `/api/v1/review/businesses/{business_id}/services` | Bearer JWT | Set Business Services | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire` | Bearer JWT | Get Published Questionnaire | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts` | Bearer JWT | List Drafts | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts` | Bearer JWT | Generate Draft | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts/{version_id}` | Bearer JWT | Get Draft | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts/{version_id}/discard` | Bearer JWT | Discard Draft | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts/{version_id}/publish` | Bearer JWT | Publish Draft | [I-13](../frontend-integration/13-review-collector.md) |
| DELETE | `/api/v1/review/businesses/{business_id}/welcome-image` | Bearer JWT | Delete Business Welcome Image | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/businesses/{business_id}/welcome-image` | Bearer JWT | Upload Business Welcome Image | [I-13](../frontend-integration/13-review-collector.md) |
| DELETE | `/api/v1/review/campaigns/{campaign_id}` | Bearer JWT | Delete Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/campaigns/{campaign_id}` | Bearer JWT | Get Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| PATCH | `/api/v1/review/campaigns/{campaign_id}` | Bearer JWT | Update Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/campaigns/{campaign_id}/activate` | Bearer JWT | Activate Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/campaigns/{campaign_id}/deactivate` | Bearer JWT | Deactivate Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/campaigns/{campaign_id}/qr` | Bearer JWT | Get Campaign Qr | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/catalog` | Bearer JWT | List Catalog | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/feedback` | Bearer JWT | List Feedback | [I-13](../frontend-integration/13-review-collector.md) |
| DELETE | `/api/v1/review/locations/{location_id}` | Bearer JWT | Delete Location | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/locations/{location_id}` | Bearer JWT | Get Location | [I-13](../frontend-integration/13-review-collector.md) |
| PATCH | `/api/v1/review/locations/{location_id}` | Bearer JWT | Update Location | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/locations/{location_id}/campaigns` | Bearer JWT | List Campaigns | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/review/locations/{location_id}/campaigns` | Bearer JWT | Create Campaign | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/review/reviews` | Bearer JWT | List Reviews | [I-13](../frontend-integration/13-review-collector.md) |

## 2. Public web-only endpoints

No Bearer token. The `/r/*` routes are the **anonymous customer collector** (customer web app on
`sendlo.one`); the creator mobile app must not call them. The two `/oauth/callback` routes are OAuth
redirect targets that the provider's browser hits; apps never call them directly.

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/oauth/callback` | None (OAuth `state`) | Callback | [Ch5](05-api-integration-guide.md) |
| GET | `/api/v1/gmb/oauth/callback` | None (OAuth `state`) | Callback | [I-14](../frontend-integration/14-gmb.md) · [GMB contract](../GMB_FRONTEND_INTEGRATION.md) |
| GET | `/api/v1/r/{public_token}` | None (`public_token` + `session_token`) | Landing | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/answers` | None (`public_token` + `session_token`) | Submit Answers | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/feedback` | None (`public_token` + `session_token`) | Submit Private Feedback | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/r/{public_token}/questionnaire` | None (`public_token` + `session_token`) | Get Questionnaire | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/questionnaire/complete` | None (`public_token` + `session_token`) | Complete Questionnaire | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/rating` | None (`public_token` + `session_token`) | Submit Rating | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/r/{public_token}/review` | None (`public_token` + `session_token`) | Get Review | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/review` | None (`public_token` + `session_token`) | Generate Review | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/review/copy` | None (`public_token` + `session_token`) | Copy Review | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/r/{public_token}/review/handoff` | None (`public_token` + `session_token`) | Get Handoff | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/review/redirect` | None (`public_token` + `session_token`) | Redirect Review | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/review/regenerate` | None (`public_token` + `session_token`) | Regenerate Review | [I-13](../frontend-integration/13-review-collector.md) |
| PUT | `/api/v1/r/{public_token}/review/text` | None (`public_token` + `session_token`) | Save Review Edit | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/r/{public_token}/services` | None (`public_token` + `session_token`) | List Services | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/services` | None (`public_token` + `session_token`) | Select Services | [I-13](../frontend-integration/13-review-collector.md) |
| GET | `/api/v1/r/{public_token}/session` | None (`public_token` + `session_token`) | Get Session | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/session` | None (`public_token` + `session_token`) | Start Session | [I-13](../frontend-integration/13-review-collector.md) |
| POST | `/api/v1/r/{public_token}/words` | None (`public_token` + `session_token`) | Submit Words | [I-13](../frontend-integration/13-review-collector.md) |

## 3. Admin-only endpoints

Routed publicly under `/api/v1/admin`, but they need an **admin** JWT (from `POST /api/v1/admin/auth/otp/verify`)
and per-route RBAC permissions. A creator token is rejected. Contract: `docs/admin-frontend-integration/`.

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/admin/admins` | Admin JWT + RBAC | List Admins | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/admins` | Admin JWT + RBAC | Create Admin | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/admins/{target_admin_id}/active` | Admin JWT + RBAC | Set Active | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/admins/{target_admin_id}/force-password-reset` | None | **Removed: answers 410** | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/admins/{target_admin_id}/reset-sign-in` | Admin JWT + RBAC | Clear an admin's number so that they enrol again | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/admins/{target_admin_id}/roles` | Admin JWT + RBAC | Assign Role | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/admins/{target_admin_id}/roles/{role_name}` | Admin JWT + RBAC | Revoke Role | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/audit-logs` | Admin JWT + RBAC | List Audit Logs | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/auth/bootstrap` | None (admin auth flow) | Bootstrap | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/auth/enroll/phone/request` | None (admin auth flow) | Enrol: send a code to the number | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/enroll/phone/verify` | None (admin auth flow) | Enrol: save the number and sign in | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/enroll/request` | None (admin auth flow) | Enrol: send a code to the email | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/enroll/verify` | None (admin auth flow) | Enrol: check the email code | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/login` | None (admin auth flow) | **Removed: answers 410** | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/logout` | Admin JWT + RBAC | Logout | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/auth/me` | Admin JWT + RBAC | Me | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/auth/otp/request` | None (admin auth flow) | Send a sign-in code | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/otp/verify` | None (admin auth flow) | Sign in with the code | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/password/forgot` | None (admin auth flow) | **Removed: answers 410** | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/password/reset` | None (admin auth flow) | **Removed: answers 410** | [Admin 1.7](../admin-frontend-integration/01-overview-and-auth.md) |
| POST | `/api/v1/admin/auth/refresh` | None (admin auth flow) | Refresh | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/automations` | Admin JWT + RBAC | List Automations | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/automations/summary` | Admin JWT + RBAC | Get Automations Summary | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/automations/{automation_id}` | Admin JWT + RBAC | Get Automation | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/channels` | Admin JWT + RBAC | Channels | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/growth` | Admin JWT + RBAC | Growth | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/messaging` | Admin JWT + RBAC | Messaging | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/overview` | Admin JWT + RBAC | Overview | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/revenue` | Admin JWT + RBAC | Revenue | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/dashboard/users` | Admin JWT + RBAC | Users | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/features` | Admin JWT + RBAC | List Features | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/features` | Admin JWT + RBAC | Create Feature | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/features/{feature_id}` | Admin JWT + RBAC | Update Feature | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/features/{feature_id}/status` | Admin JWT + RBAC | Set Feature Status | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/instagram-accounts` | Admin JWT + RBAC | List Instagram Accounts | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/instagram-accounts/summary` | Admin JWT + RBAC | Get Instagram Accounts Summary | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/instagram-accounts/{account_id}` | Admin JWT + RBAC | Get Instagram Account | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/audit-logs` | Admin JWT + RBAC | List Notification Audit Logs | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/campaigns` | Admin JWT + RBAC | List Campaigns | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/campaigns` | Admin JWT + RBAC | Create Campaign | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/campaigns/estimate` | Admin JWT + RBAC | Estimate Campaign Audience | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/campaigns/{campaign_id}` | Admin JWT + RBAC | Get Campaign | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/campaigns/{campaign_id}/cancel` | Admin JWT + RBAC | Cancel Campaign | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/campaigns/{campaign_id}/send` | Admin JWT + RBAC | Send Campaign | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/dashboard/channels` | Admin JWT + RBAC | Get Channel Stats | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/dashboard/health` | Admin JWT + RBAC | Get Health | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/dashboard/overview` | Admin JWT + RBAC | Get Dashboard Overview | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/deliveries` | Admin JWT + RBAC | List Deliveries | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/deliveries/{delivery_id}` | Admin JWT + RBAC | Get Delivery | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/deliveries/{delivery_id}/retry` | Admin JWT + RBAC | Retry Delivery | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/rules` | Admin JWT + RBAC | List Rules | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/rules` | Admin JWT + RBAC | Create Rule | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/rules/{rule_id}` | Admin JWT + RBAC | Get Rule | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/notifications/rules/{rule_id}` | Admin JWT + RBAC | Update Rule | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/templates` | Admin JWT + RBAC | List Templates | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates` | Admin JWT + RBAC | Create Template | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/templates/{template_id}` | Admin JWT + RBAC | Get Template | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates/{template_id}/preview` | Admin JWT + RBAC | Preview Template | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates/{template_id}/test-send` | Admin JWT + RBAC | Test Send Template | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/templates/{template_id}/versions` | Admin JWT + RBAC | List Versions | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates/{template_id}/versions` | Admin JWT + RBAC | Create Version | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates/{template_id}/versions/{version_id}/publish` | Admin JWT + RBAC | Publish Version | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/notifications/templates/{template_id}/versions/{version_id}/rollback` | Admin JWT + RBAC | Rollback Version | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/users/{user_id}/device-tokens` | Admin JWT + RBAC | List User Device Tokens | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/notifications/users/{user_id}/preferences` | Admin JWT + RBAC | Get User Preferences | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/operations/{operation_id}` | Admin JWT + RBAC | Get Operation | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/operations/{operation_id}/retry` | Admin JWT + RBAC | Retry Operation Step | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/payments` | Admin JWT + RBAC | List Payments | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/payments/summary` | Admin JWT + RBAC | Get Payments Summary | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/plans` | Admin JWT + RBAC | List Plans | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/plans` | Admin JWT + RBAC | Create Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/plans/free` | Admin JWT + RBAC | Get Free Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/plans/free` | Admin JWT + RBAC | Update Free Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/plans/{plan_id}` | Admin JWT + RBAC | Delete Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/plans/{plan_id}` | Admin JWT + RBAC | Update Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/plans/{plan_id}/archive` | Admin JWT + RBAC | Archive Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/plans/{plan_id}/duplicate` | Admin JWT + RBAC | Duplicate Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/plans/{plan_id}/restore` | Admin JWT + RBAC | Restore Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/ai/image-providers` | Admin JWT + RBAC | Get Ai Image Providers | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/review/ai/image-providers` | Admin JWT + RBAC | Replace Ai Image Providers | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/ai/providers` | Admin JWT + RBAC | Get Ai Providers | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/review/ai/providers` | Admin JWT + RBAC | Replace Ai Providers | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/review/businesses/{business_id}/context` | Admin JWT + RBAC | Set Business Context | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/review/catalog` | Admin JWT + RBAC | Upsert Catalog | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/niches` | Admin JWT + RBAC | List Niches | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/niches/{niche_id}` | Admin JWT + RBAC | Get Niche | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts` | Admin JWT + RBAC | List Niche Questionnaire Drafts | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts` | Admin JWT + RBAC | Generate Niche Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}` | Admin JWT + RBAC | Get Niche Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard` | Admin JWT + RBAC | Discard Niche Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/publish` | Admin JWT + RBAC | Publish Niche Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts` | Admin JWT + RBAC | List Questionnaire Drafts | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts` | Admin JWT + RBAC | Generate Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}` | Admin JWT + RBAC | Get Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/discard` | Admin JWT + RBAC | Discard Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish` | Admin JWT + RBAC | Publish Questionnaire Draft | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/roles` | Admin JWT + RBAC | List Roles | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/subscriptions` | Admin JWT + RBAC | List Subscriptions | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/subscriptions/admin-assign` | Admin JWT + RBAC | Admin Assign Plan | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/subscriptions/summary` | Admin JWT + RBAC | Get Subscriptions Summary | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/subscriptions/{subscription_id}` | Admin JWT + RBAC | Hard Delete Subscription | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/subscriptions/{subscription_id}/cancel` | Admin JWT + RBAC | Admin Cancel Subscription | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides` | Admin JWT + RBAC | Delete Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides` | Admin JWT + RBAC | Get Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/subscriptions/{subscription_id}/entitlement-overrides` | Admin JWT + RBAC | Set Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/usage/platform` | Admin JWT + RBAC | Get Platform Usage | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/usage/platform/history` | Admin JWT + RBAC | Get Platform Usage History | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/usage/{user_id}` | Admin JWT + RBAC | Get User Usage | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/users` | Admin JWT + RBAC | List Users | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/users/{user_id}` | Admin JWT + RBAC | Delete User | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/users/{user_id}` | Admin JWT + RBAC | Get User | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/users/{user_id}` | Admin JWT + RBAC | Update User | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| DELETE | `/api/v1/admin/users/{user_id}/entitlement-overrides` | Admin JWT + RBAC | Delete User Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| GET | `/api/v1/admin/users/{user_id}/entitlement-overrides` | Admin JWT + RBAC | Get User Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PUT | `/api/v1/admin/users/{user_id}/entitlement-overrides` | Admin JWT + RBAC | Set User Entitlement Override | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/users/{user_id}/hard-delete` | Admin JWT + RBAC | Hard Delete User | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| POST | `/api/v1/admin/users/{user_id}/restore` | Admin JWT + RBAC | Restore User | [Admin API](../admin-frontend-integration/03-api-reference.md) |
| PATCH | `/api/v1/admin/users/{user_id}/status` | Admin JWT + RBAC | Set User Status | [Admin API](../admin-frontend-integration/03-api-reference.md) |

## 4. Internal endpoints

Never call these from any client. `/api/v1/internal/*` needs the shared service credential;
`/api/v1/platform-analytics/*` has no auth of its own. Nginx has **no location** for either family, so
they're only reachable inside the Docker network (mainly by `admin-service`).

| Method | Path | Auth | Purpose | Docs | Routed |
|---|---|---|---|---|---|
| POST | `/api/v1/internal/otp/request` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Request Otp | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| POST | `/api/v1/internal/otp/verify` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Verify Otp | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/users` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Users | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Delete User | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/users/{user_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get User | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| PATCH | `/api/v1/internal/users/{user_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Update User | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/users/{user_id}/contact-info` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get User Contact Info | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Purge User | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| POST | `/api/v1/internal/users/{user_id}/restore` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Restore User | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| PATCH | `/api/v1/internal/users/{user_id}/status` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Set User Status | [Ch4](04-authentication-guide.md) · [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/instagram-accounts` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Instagram Accounts | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/instagram-accounts/summary` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Instagram Accounts Summary | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/instagram-accounts/token-expiring-soon` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Instagram Accounts Token Expiring Soon | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/instagram-accounts/{account_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Instagram Account | [Ch5](05-api-integration-guide.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Purge User Instagram Accounts | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/automations` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Automations | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/automations/summary` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Automations Summary | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/automations/{automation_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Automation | [Ch5](05-api-integration-guide.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Purge User Automations | [Ch5](05-api-integration-guide.md) | **no** |
| GET | `/api/v1/internal/features` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Features | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| POST | `/api/v1/internal/features` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Feature | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/features/{feature_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Update Feature | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/features/{feature_id}/status` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Set Feature Status | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/payments` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Payments | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/payments/summary` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Payments Summary | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/plans` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Plans | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| POST | `/api/v1/internal/plans` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/plans/free` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Free Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/plans/free` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Update Free Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| DELETE | `/api/v1/internal/plans/{plan_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Delete Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/plans/{plan_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Update Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/plans/{plan_id}/archive` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Archive Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| POST | `/api/v1/internal/plans/{plan_id}/duplicate` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Duplicate Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PATCH | `/api/v1/internal/plans/{plan_id}/restore` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Restore Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/subscriptions` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Subscriptions | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| POST | `/api/v1/internal/subscriptions/admin-assign` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Assign Plan | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/subscriptions/expiring-soon` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Subscriptions Expiring Soon | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/subscriptions/summary` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Subscriptions Summary | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| DELETE | `/api/v1/internal/subscriptions/{subscription_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Hard Delete Subscription | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| POST | `/api/v1/internal/subscriptions/{subscription_id}/admin-cancel` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Admin Cancel Subscription | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| DELETE | `/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Delete Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PUT | `/api/v1/internal/subscriptions/{subscription_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Set Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Delete User Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/internal/users/{user_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get User Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| PUT | `/api/v1/internal/users/{user_id}/entitlement-overrides` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Set User Entitlement Override | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Purge User | [I-8](../frontend-integration/08-payment-service.md) | **no** |
| GET | `/api/v1/platform-analytics/channels` | None (not routed by nginx) | Get Channels | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/growth` | None (not routed by nginx) | Get Growth | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/messaging` | None (not routed by nginx) | Get Messaging | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/metric-definitions` | None (not routed by nginx) | Get Metric Definitions | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/overview` | None (not routed by nginx) | Get Overview | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/revenue` | None (not routed by nginx) | Get Revenue | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/platform-analytics/users` | None (not routed by nginx) | Get Users | [I-9](../frontend-integration/09-analytics-service.md) | **no** |
| GET | `/api/v1/internal/usage/platform` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Platform Usage | [I-10](../frontend-integration/10-usage-service.md) | **no** |
| GET | `/api/v1/internal/usage/platform/history` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Platform Usage History | [I-10](../frontend-integration/10-usage-service.md) | **no** |
| GET | `/api/v1/internal/usage/threshold-check` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Usage Threshold Hits | [I-10](../frontend-integration/10-usage-service.md) | **no** |
| GET | `/api/v1/internal/usage/{user_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get User Usage | [I-10](../frontend-integration/10-usage-service.md) | **no** |
| GET | `/api/v1/internal/campaigns` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Campaigns | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/campaigns` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Campaign | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/campaigns/{campaign_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Campaign | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/campaigns/{campaign_id}/cancel` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Cancel Campaign | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/campaigns/{campaign_id}/send` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Send Campaign | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/dashboard/channels` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Channel Stats | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/dashboard/health` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Health | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/dashboard/overview` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Overview | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/deliveries` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Deliveries | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/deliveries/{delivery_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Delivery | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/deliveries/{delivery_id}/retry` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Retry Delivery | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/rules` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Rules | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/rules` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Rule | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/rules/{rule_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Rule | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| PATCH | `/api/v1/internal/rules/{rule_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Update Rule | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/templates` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Templates | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Template | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/templates/{template_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Template | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates/{template_id}/preview` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Preview Template | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates/{template_id}/test-send` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Test Send Template | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/templates/{template_id}/versions` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Versions | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates/{template_id}/versions` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Create Version | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates/{template_id}/versions/{version_id}/publish` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Publish Version | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| POST | `/api/v1/internal/templates/{template_id}/versions/{version_id}/rollback` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Rollback Version | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/users/{user_id}/device-tokens` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List User Device Tokens | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| GET | `/api/v1/internal/users/{user_id}/preferences` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get User Preferences | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Purge User Notification Data | [I-11](../frontend-integration/11-notification-service.md) | **no** |
| DELETE | `/api/v1/internal/users/{user_id}/purge` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Purge User Whatsapp Data | [I-12](../frontend-integration/12-whatsapp-service.md) | **no** |
| GET | `/api/v1/internal/whatsapp-outbound-sends/{outbound_send_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Unknown Outbound Send | [I-12](../frontend-integration/12-whatsapp-service.md) | **no** |
| GET | `/api/v1/internal/whatsapp-inbound-dlq` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Inspect Inbound Dlq | [Runbook §5.9](../operations/runbook.md#59-whatsapp-recover-inbound-messages-wa-2) | **no** |
| POST | `/api/v1/internal/whatsapp-inbound-dlq/replay` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Replay Inbound Dlq | [Runbook §5.9](../operations/runbook.md#59-whatsapp-recover-inbound-messages-wa-2) | **no** |
| GET | `/api/v1/internal/whatsapp/send-limits` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Send Limits | [Runbook §5.10](../operations/runbook.md#510-whatsapp-connection-health-held-messages-send-limits-wa-3) | **no** |
| PUT | `/api/v1/internal/whatsapp/send-limits` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Put Send Limits | [Runbook §5.10](../operations/runbook.md#510-whatsapp-connection-health-held-messages-send-limits-wa-3) | **no** |
| GET | `/api/v1/internal/events/whatsapp/held` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Held Whatsapp Events (webhook-service) | [Runbook §5.10](../operations/runbook.md#510-whatsapp-connection-health-held-messages-send-limits-wa-3) | **no** |
| POST | `/api/v1/internal/events/whatsapp/requeue` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Requeue Whatsapp Events (webhook-service) | [Runbook §5.9](../operations/runbook.md#59-whatsapp-recover-inbound-messages-wa-2) | **no** |
| GET | `/api/v1/internal/review/ai/image-providers` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Ai Image Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| PUT | `/api/v1/internal/review/ai/image-providers` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Replace Ai Image Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/ai/image-providers/effective` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Effective Ai Image Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/ai/providers` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Ai Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| PUT | `/api/v1/internal/review/ai/providers` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Replace Ai Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/ai/providers/effective` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Effective Ai Providers | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| PUT | `/api/v1/internal/review/businesses/{business_id}/context` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Upsert Super Admin Context | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| PUT | `/api/v1/internal/review/catalog` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Upsert Catalog | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/niches` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Niches | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/niches/{niche_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Niche | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Drafts | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Generate Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Discard Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/publish` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Publish Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | List Drafts | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Generate Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| GET | `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Get Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/discard` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Discard Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |
| POST | `/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish` | Service credential (`ADMIN_SERVICE_CREDENTIAL`) | Publish Draft | [I-13](../frontend-integration/13-review-collector.md) | **no** |

## 5. Webhooks

Inbound provider callbacks. Verified by provider signature/verify token. Never called by a client.

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| POST | `/api/v1/webhook/razorpay` | Provider signature (HMAC) | Receive Razorpay Webhook | [I-8](../frontend-integration/08-payment-service.md) |
| GET | `/api/v1/webhook` | Meta verify token (query) | Verify Webhook | — |
| POST | `/api/v1/webhook` | Provider signature (HMAC) | Receive Webhook | — |
| POST | `/api/v1/webhook/meta` | Provider signature (HMAC) | Receive Webhook Legacy | — |

## 6. Ops

| Method | Path | Auth | Purpose | Docs |
|---|---|---|---|---|
| GET | `/api/v1/billing/health` | None | Get Billing Health | [I-8](../frontend-integration/08-payment-service.md) |

