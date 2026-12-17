# 4. Data Models (TypeScript)

Field names and nullability match the wire format exactly (`snake_case`, from the Pydantic schemas listed
above each interface). Don't rename fields inside your `api/` layer — pass them straight from the unwrapped
envelope into these shapes.

## 4.1 Admin identity & sessions — `admin-service/app/schemas/admin_auth.py`, `admin_management.py`

```ts
interface AdminUserResponse {
  id: string;                      // UUID
  email: string;
  name: string;
  is_active: boolean;
  phone_enrolled: boolean;          // false: must enrol a mobile number before signing in by phone (Chapter 1.7)
  roles: string[];                  // e.g. ["ADMIN", "SUPPORT"] — role names, not permission codes
}

interface TokenResponse {           // POST /auth/otp/verify, POST /auth/enroll/phone/verify
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;               // seconds until access_token expires (900 at defaults)
  admin: AdminUserResponse;
}

interface RefreshResponse {         // POST /auth/refresh — no `admin` object, re-fetch /me if needed
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
}

interface MeResponse {
  admin: AdminUserResponse;
  permissions: string[];    // effective permission codes, already resolved (see Chapter 2.3)
}

// Request bodies
interface BootstrapRequest { secret: string; name: string; }
interface OtpRequest { phone: string; }                  // POST /auth/otp/request
interface OtpVerify { phone: string; code: string; }     // POST /auth/otp/verify
interface RefreshRequest { refresh_token: string; }
interface CreateAdminRequest { email: string; name: string; }
interface SetActiveRequest { is_active: boolean; }
interface RoleAssignmentRequest { role: string; }
// First sign-in: POST /auth/enroll/{request,verify,phone/request,phone/verify}
interface EnrollRequest { email: string; }
interface EnrollVerify { email: string; code: string; }
interface EnrollmentToken { enrollment_token: string; }   // `data` of /auth/enroll/verify; lasts 15 minutes
interface EnrollPhoneRequest { enrollment_token: string; phone: string; }
interface EnrollPhoneVerify { enrollment_token: string; code: string; }       // -> TokenResponse
```
`POST /auth/logout` and `POST /admins/{id}/reset-sign-in` take no request body — see Chapter 3.6
and 1.7/1.8 for their behavior.

## 4.2 Users — `auth-service/app/schemas/auth.py::UserResponse`

```ts
interface UserResponse {
  id: string;               // UUID
  name: string;
  email: string;
  phone: string | null;
  avatar_url: string | null;
  is_active: boolean;
  email_verified: boolean;
  phone_verified: boolean;
  google_linked: boolean;
  created_at: string;       // ISO 8601 datetime
}
```
Note what's **not** here: no `updated_at`, no soft-delete flag, no last-login timestamp, no subscription/
plan info (join to `/subscriptions` client-side by `user_id` if you need to show a user's plan on their
detail page — there is no single endpoint that returns both). **This is still true even after the Admin
Control Plane project's lifecycle mutations below** — a deleted/suspended user's `UserResponse` looks
identical in shape to an active one; the only signal is `is_active: false`, which is ambiguous between
"suspended" and "was never active" — if your UI needs to distinguish DELETED from SUSPENDED, you have to
track the outcome of your own last mutation call client-side (the response `message` — `"User
activated"`/`"User suspended"`/`"User deleted"`/`"User restored"` — or watch for a `409` on the wrong
action), the response body alone won't tell you.

### User lifecycle mutation payloads — new, not previously documented

```ts
interface UserUpdateRequest { name?: string; phone?: string; } // PATCH /users/{id} — no email/google_id/avatar_url field exists
interface UserSetStatusRequest { is_active: boolean; reason?: string; } // PATCH /users/{id}/status
interface UserDeleteRequest { reason: string; } // DELETE /users/{id} — reason is REQUIRED here, optional above
```
All three mutation endpoints return the updated `UserResponse` in `data` — same shape as `GET
/users/{id}`, no separate "mutation result" shape.

## 4.3 Plans — `payment-service/app/schemas/internal_admin.py::InternalPlanResponse`

```ts
interface InternalPlanResponse {
  id: string;                       // UUID
  slug: string;
  name: string;
  description: string | null;
  amount: number;                   // smallest currency unit (paise for INR) — see Chapter 3.3
  currency: string;                 // e.g. "INR"
  billing_interval: string;         // BillingInterval enum value — see payment-service/app/models/enums.py
  trial_days: number;
  active: boolean;
  provider_plan_id: string | null;  // Razorpay-side Plan ID cache — null after a repricing edit, see Ch. 3.3
  limits: Record<string, unknown>;
  features: Record<string, unknown>;
  allow_auto_subscription: boolean;
  allow_manual_payment: boolean;
  customizable: boolean;
  display: Record<string, unknown>;
  archived_at: string | null;       // NEW, not previously documented — see Chapter 3.3's archive/restore.
                                     // Independent of `active` — archiving does NOT hide a plan from the
                                     // creator-facing catalog or block new checkouts by itself.
  created_at: string;               // ISO 8601 datetime
  updated_at: string;
}

// Request bodies (admin-service's own admin_management_service/schemas/plan.py — a
// subset/reshaping of the above; identical fields, see Chapter 3.3 for exact rules)
interface PlanCreateRequest {
  slug: string; name: string; description?: string | null;
  amount: number; currency?: string; billing_interval: string; trial_days?: number;
  active?: boolean; allow_auto_subscription?: boolean; allow_manual_payment?: boolean; customizable?: boolean;
  limits?: Record<string, unknown>; features?: Record<string, unknown>; display?: Record<string, unknown>;
}
interface PlanUpdateRequest {
  // Every field optional. slug/billing_interval deliberately absent — see Chapter 3.3.
  name?: string; description?: string | null; amount?: number; currency?: string; trial_days?: number;
  active?: boolean; allow_auto_subscription?: boolean; allow_manual_payment?: boolean; customizable?: boolean;
  limits?: Record<string, unknown>; features?: Record<string, unknown>; display?: Record<string, unknown>;
}
interface PlanDuplicateRequest { new_slug: string; new_name: string; } // POST /plans/{id}/duplicate — new
```
`limits`/`display` are free-form JSON objects on the backend (no fixed schema enforced by Pydantic beyond
"is a dict") — treat as opaque key/value data in generic UI. **`features` is different**: every leaf path
you set is now validated against a fixed registry (`sendlo_shared.feature_registry.FEATURE_PATHS`,
surfaced to you via `GET /features` — Chapter 3.10) — an unrecognized dotted path (e.g. a typo'd
`workflow.followgate` instead of `workflow.follow_gate`) is rejected, not silently stored-and-ignored.
Build the plan/override `features` editor off the live `GET /features` catalog rather than a free-text
JSON blob, so a typo surfaces at edit time, not as a silently-broken entitlement discovered later.

## 4.4 Subscriptions — `payment-service/app/schemas/internal_admin.py::InternalSubscriptionResponse`

```ts
interface InternalSubscriptionResponse {
  id: string;                        // UUID
  user_id: string;                   // UUID — join to UserResponse client-side via GET /users/{id}
  plan_id: string;                   // UUID — join to InternalPlanResponse client-side via GET /plans
  status: "PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED";
  renewal_mode: "AUTO" | "MANUAL";   // AUTO = real Razorpay auto-debit subscription; MANUAL = pay-again-before-period-end, no Razorpay Subscription object
  trial_end: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  cancel_at_period_end: boolean;
  cancelled_at: string | null;
  grace_until: string | null;        // set during a payment-failure grace period
  pending_plan_id: string | null;    // set mid-upgrade/downgrade, before the change takes effect
  created_at: string;
  updated_at: string;
}
```
No embedded user or plan object — every reference is a bare UUID. If the Subscriptions screen needs to
show a user's name/email or a plan's name inline (it almost certainly should), you must join client-side:
fetch the page of subscriptions, then batch-resolve the distinct `user_id`s via `GET /users/{id}` and
`plan_id`s via `GET /plans` (cache the plan list — it's small and unpaginated, see Chapter 3.3). There is no
"expand"/`include` query param on this endpoint.

## 4.4a Entitlement overrides — `payment-service/app/schemas/internal_admin.py::EntitlementOverrideResponse` — new, not previously documented

```ts
interface EntitlementOverrideResponse {
  user_id: string;                     // UUID — CORRECTED: the model is now user-keyed, not subscription-keyed
  subscription_id: string | null;      // UUID — CORRECTED: now nullable. A free-tier user with an override
                                        // but no subscription at all (or no *current* one) has this null;
                                        // don't assume it's always present.
  limits_override: Record<string, number>;    // only overridden keys present; -1 = unlimited, 0 = disabled
  features_override: Record<string, unknown>; // only overridden keys present, validated against GET /features
  note: string | null;                 // free-text reason an admin set this — always show it in the UI
  created_by_admin_id: string | null;  // the admin who last set it — a plain string, not a joinable FK
                                        // (admin.admin_users lives in a different service's schema)
  updated_at: string;                  // ISO 8601
}
```
`GET .../entitlement-overrides` returns this shape or bare `null` in `data` (no override set — not a
`404`). `limits_override`/`features_override` are **deltas only** — any key absent here falls back to
the subscription's plan's own value untouched; `PUT` replaces both objects wholesale (not a merge-patch),
so always resend both halves together from a form pre-filled with the current `GET`. See
[Chapter 3.4](03-api-reference.md#34-subscriptions--subscriptions) for the full endpoint contract.

## 4.5 Payments — `payment-service/app/schemas/internal_admin.py::InternalPaymentResponse`

```ts
interface InternalPaymentResponse {
  id: string;                          // UUID
  user_id: string;                     // UUID
  plan_id: string;                     // UUID
  subscription_id: string | null;      // null for a one-time (non-subscription) payment, if applicable
  provider_order_id: string | null;    // Razorpay order id
  provider_payment_id: string | null;  // Razorpay payment id — null until the payment actually reaches Razorpay
  amount: number;                      // smallest currency unit, same convention as Plan.amount
  currency: string;
  status: "CREATED" | "AUTHORIZED" | "CAPTURED" | "FAILED" | "REFUNDED";
  method: string | null;               // e.g. "card"/"upi"/"netbanking" — null until captured
  error_code: string | null;
  error_description: string | null;
  captured_at: string | null;
  created_at: string;
}
```
Same join-client-side note as Subscriptions applies for `user_id`/`plan_id`. `error_code`/
`error_description` are only populated for failed payments — build the Payments table to conditionally show
an error column/tooltip rather than always rendering an empty cell.

## 4.5a Usage — `usage-service/app/schemas/usage.py` (proxied via `/admin/usage/*`) — new, not previously documented

```ts
type QueryableUsageMetric = "monthly_messages" | "monthly_dm" | "monthly_comments" | "automation_runs";

interface UsageMetricSummary {
  metric: QueryableUsageMetric;
  label: string;                // human-readable, e.g. "Direct Messages"
  unit: string;                 // e.g. "messages", "runs"
  used: number;
  limit: number;                 // -1 = unlimited
  remaining: number;             // -1 = unlimited; otherwise max(limit - used, 0), pre-computed server-side
  period_start: string;          // ISO 8601 — always the 1st of the current UTC calendar month
  period_end: string;            // ISO 8601 — always the 1st of next UTC calendar month
}
// GET /usage/{user_id} → UsageMetricSummary[], always exactly 4 entries

interface PlatformMetricSummary {
  metric: QueryableUsageMetric;
  label: string; unit: string;
  used: number;                  // aggregate across every user — no per-user `limit` concept at this scope
  period_start: string; period_end: string;
}
// GET /usage/platform → PlatformMetricSummary[], always exactly 4 entries
```
Only these 4 of the platform's 9 plan-limit metrics are ever queryable — see
[Chapter 3.9](03-api-reference.md#39-usage--usage) for which 5 have no summary endpoint at all, admin or
creator-facing.

## 4.5a Features — `payment-service/app/schemas/internal_admin.py::InternalFeatureResponse` — new, not previously documented

```ts
type FeatureType = "BOOLEAN" | "NUMERIC" | "CONFIG"; // display/input-rendering hint only — storage is
                                                       // identical JSONB regardless of type
type FeatureStatus = "ACTIVE" | "DEPRECATED";

interface InternalFeatureResponse {
  id: string;                    // UUID
  key: string;                   // dotted leaf path, e.g. "workflow.follow_gate" — matches a
                                  // Plan.features / entitlement-override leaf exactly
  name: string;
  description: string | null;
  type: FeatureType;
  default_value: unknown;        // shape depends on `type` — boolean for BOOLEAN, number for NUMERIC, etc.
  status: FeatureStatus;
  is_configurable: boolean;
  created_at: string; updated_at: string;
}

interface FeatureCreateRequest {
  key: string; name: string; description?: string | null;
  type: FeatureType; default_value?: unknown; is_configurable?: boolean;
}
interface FeatureUpdateRequest {
  // key is NOT editable — creation-only, same convention as Plan.slug
  name?: string; description?: string | null; default_value?: unknown; is_configurable?: boolean;
}
interface FeatureStatusRequest { status: FeatureStatus; }
```
`GET /features` → `InternalFeatureResponse[]`, unpaginated. This is the catalog to build the Plan/
entitlement-override `features` editor against — see [Chapter 4.3](#43-plans--payment-serviceappschemasinternal_adminpyinternalplanresponse)'s
note on why a free-text JSON blob for `features` is the wrong UI now that a validated registry exists.

## 4.6 Roles & permissions catalog — `admin-service/app/api/v1/roles.py`

```ts
interface RoleCatalogEntry { id: string; name: string; description: string | null; }
interface PermissionCatalogEntry { id: string; code: string; description: string | null; }
interface RolesResponse { roles: RoleCatalogEntry[]; permissions: PermissionCatalogEntry[]; }
```

## 4.7 Audit log — `admin-service/app/api/v1/audit_logs.py`

```ts
interface AdminAuditLogEntry {
  id: string;                     // UUID
  admin_user_id: string | null;   // null only for the bootstrap entry
  action:
    | "admin.bootstrap_super_admin" | "admin.login" | "admin.create" | "admin.set_active"
    | "admin.assign_role" | "admin.revoke_role" | "admin.phone_enrolled" | "admin.reset_sign_in"
    | "admin.password_reset" | "admin.force_password_reset"   // old rows only
    | "plan.create" | "plan.update";                  // see Chapter 3.8's full table
  target_type: "admin_user" | "plan" | null;
  target_id: string | null;       // null for a FAILED plan.create specifically — see Chapter 3.8
  payload: Record<string, unknown>; // shape varies per action, see Chapter 3.8's table
  created_at: string;
}
```

## 4.8 The dashboard "metric block" shape (repeated across Chapter 3.1)

```ts
interface MetricBlock {
  value: number | null;
  previous_period: number | null;
  growth_pct: number | null;   // null if previous_period was 0/null
}
interface TrendPoint { date: string; value: number; }  // date is "YYYY-MM-DD"
```

## 4.9 The universal response envelope

```ts
interface ResponseMetadata {
  request_id: string | null;
  page: number | null;
  page_size: number | null;
  total: number | null;
}

interface APIResponse<T> {
  success: boolean;
  message: string;
  data: T | null;
  errors: Array<{ code?: string; message: string; field?: string; type?: string }>;
  metadata: ResponseMetadata | null;
}
```
See Chapter 5.1 for the two distinct shapes `errors[]` takes depending on failure type.

## 4.10 Notifications — `notification-service/app/schemas/*` — new, not previously documented

All notification-domain interfaces (`NotificationTemplate`, `NotificationTemplateVersion`,
`NotificationRule`, `NotificationDelivery`, `NotificationCampaign`, `CampaignDetail`,
`DashboardOverview`, `NotificationHealth`, `DeviceToken`, `NotificationPreferences`, plus the
`EmailContent`/`InAppContent`/`PushContent` template-content union) are defined inline in
[Chapter 6](06-notifications.md), next to the endpoint that returns each one, rather than duplicated here
— the domain is large enough that keeping type and endpoint together in one chapter is more useful than
a separate flat list. `DeviceToken` and `NotificationPreferences` are wire-identical to the creator-facing
versions in [`../frontend-integration/11-notification-service.md`](../frontend-integration/11-notification-service.md#data-models).
