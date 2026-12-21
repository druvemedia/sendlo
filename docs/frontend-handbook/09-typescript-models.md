# 9. TypeScript Models

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

The complete, canonical set of interfaces for the whole app. `api/*.ts` (Chapter 8) and every hook
(Chapters 5, 13) should import from these files, never redeclare inline shapes.

## `types/envelope.ts`

```ts
export interface ApiErrorDetail { code?: string; field?: string; message: string; type?: string; }
export interface ApiResponseMetadata { request_id: string | null; page: number | null; page_size: number | null; total: number | null; }
export interface ApiEnvelope<T> { success: boolean; message: string; data: T | null; errors: ApiErrorDetail[]; metadata: ApiResponseMetadata | null; }
```

## `types/auth.ts`

```ts
export interface User {
  id: string;                 // UUID
  name: string;
  email: string | null;       // null only while onboarding_required
  phone: string | null;
  avatar_url: string | null;  // NEW (Profile Management) — always a Sendlo-hosted
                               // MinIO URL (under /avatars/...), never a raw Google
                               // CDN URL, even when the picture originated from Google.
  is_active: boolean;
  email_verified: boolean;
  phone_verified: boolean;
  google_linked: boolean;
  onboarding_required: boolean; // additive (2026-12-21) — show only onboarding while true; absent = false
  apple_linked: boolean;      // additive (Sign in with Apple) — treat as optional/false on older backends
  created_at: string;         // ISO 8601
}
// NOTE: there is no `has_credential` field here. See §9.7 below.

export interface ProfileUpdateInput { name: string; }

export interface Session {
  id: string;                             // UUID — also the JWT `sid` claim for that device
  device_name: string | null;
  browser: string | null;
  os: string | null;
  login_method: "PHONE_OTP" | "GOOGLE" | "APPLE" | "EMAIL_PASSWORD" | "PHONE_PASSWORD"; // last two: old rows only
  created_at: string;
  last_seen_at: string | null;
  is_current: boolean;
}

// Deliberately a DIFFERENT shape from Session — do not merge these two interfaces.
export interface LoginHistoryEntry {
  browser: string | null;
  os: string | null;
  login_method: string;
  created_at: string;
  last_seen_at: string | null;
  active: boolean;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;         // seconds
}

export interface RegistrationStep {
  registration_id: string;    // opaque — never parse
  next_step: "verify_otp" | "add_missing_identifier" | "complete";
}

// --- Request input types ---
export interface RegisterStartInput { name: string; phone: string; }
export interface RegisterResendOtpInput { registration_id: string; channel: "email" | "phone"; }
export interface RegisterVerifyOtpInput { registration_id: string; channel: "email" | "phone"; code: string; }
export interface RegisterAddIdentifierInput { registration_id: string; email: string; }
export interface RegisterCompleteInput { registration_id: string; device_id?: string; device_name?: string; }
export interface LoginCodeRequestInput { phone: string; }
export interface LoginCodeVerifyInput { phone: string; code: string; device_id?: string; device_name?: string; }
export interface RecoveryRequestInput { email: string; }
export interface RecoveryVerifyInput { email: string; code: string; }
export interface RecoveryToken { recovery_token: string; expires_in: number; }
export interface RecoveryPhoneRequestInput { recovery_token: string; phone: string; }
export interface RecoveryPhoneVerifyInput { recovery_token: string; code: string; device_id?: string; device_name?: string; }
export interface CodeDestination { channel: "phone" | "email"; destination: string; } // masked
export interface GoogleCallbackInput { code: string; redirect_uri?: string; device_id?: string; device_name?: string; }
export interface ChangeEmailStartInput { new_email: string; otp_code?: string; }
export interface ChangePhoneStartInput { new_phone: string; otp_code?: string; }
export interface VerifyCodeInput { code: string; }
```

## `types/instagram.ts`

> **Updated**: `facebook_page_id` removed (Instagram OAuth migrated from Facebook Login for Business to
> Instagram Login — see
> [`INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`](../INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md)).
> Seven profile-enrichment fields added. `CreatorMedia`/`MediaListResult`/`MediaSyncResult` are new.

```ts
export type InstagramAccountType = "BUSINESS" | "MEDIA_CREATOR" | "PERSONAL";

export interface InstagramAccount {
  id: string;                              // UUID — pass as `instagram_account_id` when creating an automation
  instagram_user_id: string;
  username: string | null;
  account_type: InstagramAccountType | null;
  name: string | null;                      // profile display name
  profile_picture_url: string | null;
  followers_count: number | null;
  media_count: number | null;
  biography: string | null;
  website: string | null;
  profile_refreshed_at: string | null;      // ISO 8601 — when profile fields were last fetched
  connected: boolean;
  token_expires_at: string | null;
  created_at: string;
}
// REMOVED: facebook_page_id — no Facebook Page exists in the Instagram Login flow.
// All 7 profile fields above are best-effort/nullable; a fully-connected account can legitimately
// have every one of them null (Meta doesn't guarantee any of them on every response).

export interface InstagramStatus {
  connected: boolean;
  username: string | null;
  account_type: string | null;
  token_valid: boolean;
  webhook_subscribed: boolean;   // always mirrors `connected` — not an independent signal
}

export interface ConnectResponse { authorization_url: string; }

export interface OAuthCallbackDenied { error: string; error_description: string | null; }
export type OAuthCallbackResult = InstagramAccount | OAuthCallbackDenied | null;

// --- Media (new) ---
export type MediaType = "IMAGE" | "VIDEO" | "CAROUSEL_ALBUM";
// A Reel is identified by `media_product_type === "REELS"` — NOT by `media_type`, which never
// distinguishes a Reel from a regular video post.
export type MediaProductType = "FEED" | "REELS" | "STORY";

export interface CreatorMedia {
  id: string;
  instagram_account_id: string;
  platform: "INSTAGRAM";              // modeled as a string/enum for future non-Instagram platforms
  platform_media_id: string;
  caption: string | null;
  media_type: MediaType | null;
  media_product_type: MediaProductType | null;
  media_url: string | null;
  thumbnail_url: string | null;
  permalink: string | null;            // link to the post on instagram.com
  posted_at: string | null;
  like_count: number | null;
  comments_count: number | null;
  created_at: string;                  // when Sendlo synced it, not when it was originally posted
}

export interface MediaListResult { items: CreatorMedia[]; total: number; }
export interface MediaSyncResult { synced_count: number; items: CreatorMedia[]; }
export interface MediaListParams { limit?: number; offset?: number; } // the ONE paginated endpoint in the product
```

> **`media_url`/`thumbnail_url` expire — `permalink` does not.** A backend worker
> (`media_url_refresh_worker`, ~20h cadence) keeps both fresh automatically; there is **no field in
> `CreatorMedia` exposing when they were last refreshed** (it's tracked backend-internally only — not
> part of the API response). Don't add a `media_url_refreshed_at` field to this interface, and don't
> persist either URL in a long-lived client cache expecting it to stay valid — always re-fetch rather
> than reuse a value from a previous app session.

## `types/automation.ts`

```ts
export type MatchType = "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX" | "ANY_COMMENT";
// ANY_COMMENT matches every valid incoming comment unconditionally (emoji-only, mixed, punctuation-only,
// all of it) and never inspects `keyword`. `keyword` is optional for this mode — the server defaults it
// to the display label "Any comment" if omitted, or stores a custom label verbatim otherwise. See
// ../frontend-integration/03-data-models-and-types.md#any_comment--match-every-comment-no-keyword-required
// for the full contract, including the priority-ordering and mode-switch caveats.

// UPDATED — see ../../WORKFLOW_ENGINE_INTEGRATION.md for the full workflow-builder contract
// (Workflow/WorkflowStep/BuilderOptions/etc.) this file only summarizes the Automation additions.
export type MediaScope = "ALL_MEDIA" | "SPECIFIC_MEDIA";

export interface Automation {
  id: string;
  user_id: string;
  instagram_account_id: string;
  trigger_type: string;               // always "COMMENT" today
  keyword: string;
  match_type: MatchType;
  message_template: string;
  link: string | null;
  instagram_media_id: string | null;  // NEW — CreatorMedia.platform_media_id; null when media_scope is ALL_MEDIA
  media_scope: MediaScope;             // NEW — server-derived from instagram_media_id, never client-set directly
  workflow_id: string | null;          // NEW — read-only; set once a workflow has been published for this automation
  workflow_version: number | null;     // NEW — read-only, denormalized Workflow.version
  follow_gate_enabled: boolean;        // NEW — read-only, derived; true iff the published workflow has an
                                        // active FOLLOW_GATE step. Not settable directly. Correction: no
                                        // longer an env-var flag — publishing requires the creator's plan to
                                        // have `features.workflow.follow_gate: true` (PaymentPlan.features,
                                        // see ../frontend-integration/08-payment-service.md), enforced at
                                        // both publish time and every execution — see
                                        // WORKFLOW_ENGINE_INTEGRATION.md's FOLLOW_GATE section.
  enabled: boolean;
  priority: number;
  cooldown_seconds: number;
  max_triggers_per_user: number | null;
  dry_run: boolean;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface AutomationCreateInput {
  instagram_account_id: string;
  keyword?: string;                       // required for every match_type EXCEPT "ANY_COMMENT"
  match_type?: MatchType;                 // default CONTAINS
  message_template: string;
  link?: string | null;
  instagram_media_id?: string | null;      // NEW — presence => SPECIFIC_MEDIA automation
  priority?: number;                       // default 0
  cooldown_seconds?: number;               // default 0
  max_triggers_per_user?: number | null;
  dry_run?: boolean;                       // default false
}

// All fields optional. Only include fields you actually intend to change —
// `link: null` / `instagram_media_id: null` / `max_triggers_per_user: null` explicitly CLEAR those fields.
export interface AutomationUpdateInput {
  keyword?: string;
  match_type?: MatchType;
  message_template?: string;
  link?: string | null;
  instagram_media_id?: string | null;      // NEW — explicit null switches back to ALL_MEDIA
  priority?: number;
  cooldown_seconds?: number;
  max_triggers_per_user?: number | null;
  dry_run?: boolean;
  enabled?: boolean;
}

// workflow_id/workflow_version are NOT settable via AutomationCreateInput/AutomationUpdateInput —
// they're only ever set by publishing a workflow (see WORKFLOW_ENGINE_INTEGRATION.md §4).

// --- Message Templates (new) — a standalone library, NOT yet referenced by Automation.
// There is no `template_id` field on Automation; do not add one to AutomationCreateInput/
// AutomationUpdateInput above until the backend actually adds that wiring.
export type MessageTemplateType = "DM" | "PUBLIC_REPLY" | "GENERIC";

export interface MessageTemplate {
  id: string;
  user_id: string;
  name: string;
  type: MessageTemplateType;
  content: string;
  variables: string[];    // server-computed from `content` — read-only, never send in a request
  version: number;
  created_at: string;
  updated_at: string;
}

export interface MessageTemplateCreateInput {
  name: string;
  type?: MessageTemplateType;   // default GENERIC
  content: string;
}

export interface MessageTemplateUpdateInput {
  name?: string;
  type?: MessageTemplateType;
  content?: string;
}
```

### 9.5a Allowed template placeholders (shared by `Automation.message_template` and `MessageTemplate.content`)

`{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`, `{{creator_name}}` — the fifth token,
`{{creator_name}}`, is new. Any other `{{token}}` in a `MessageTemplate.content` is rejected server-side
at create/update time with a `422` naming the specific bad token; mirror this exact five-item allowlist
in any placeholder-helper UI.

## `types/payment.ts`

```ts
export type BillingInterval = "MONTHLY" | "YEARLY" | "ONE_TIME";
export type SubscriptionStatus = "PENDING" | "TRIAL" | "ACTIVE" | "PAST_DUE" | "CANCELLED" | "EXPIRED";
export type PaymentStatus = "CREATED" | "AUTHORIZED" | "CAPTURED" | "FAILED" | "REFUNDED";
export type InvoiceStatus = "ISSUED" | "PAID" | "VOID";
export type RenewalMode = "AUTO" | "MANUAL";
export type CheckoutSessionState = "CREATED" | "VERIFYING" | "PENDING" | "PAID" | "FAILED" | "EXPIRED" | "CANCELLED";

// Payment Service 2.0.1 ("Plan Configurability") — limits: numeric caps,
// -1 = unlimited, {} (Enterprise only) = "fully negotiated, nothing fixed".
// features: grouped by domain, only capabilities that actually exist today.
export interface PlanLimits {
  accounts?: number; automations?: number; workflow_steps?: number;
  message_templates?: number; active_workflows?: number;
  // Reserved caps — no "used" data source exists anywhere in the backend
  // yet (no service exposes a message/comment/DM count). Configuration
  // only; don't build a live usage meter for these three specifically.
  monthly_messages?: number; monthly_comments?: number; monthly_dm?: number;
}
export interface WatermarkConfig {
  enabled: boolean;
  type: "text" | "image";
  text: string | null;
  image: string | null;
  position: "footer" | "header" | "prefix" | "suffix";
  opacity: number;    // 0-100
  size: "small" | "medium" | "large";
}
export interface PlanFeatures {
  instagram?: { enabled: boolean; interactive_buttons: boolean; public_reply: boolean; hide_comment: boolean };
  workflow?: { builder: boolean; wait_step: boolean; media_specific_automation: boolean; follow_gate: boolean }; // follow_gate corrected — was an env-var flag, now a real per-plan entitlement, see WORKFLOW_ENGINE_INTEGRATION.md
  branding?: { watermark: WatermarkConfig };
  support?: { priority: boolean };
}
export type PlanCTA = "BUY_NOW" | "START_TRIAL" | "CONTACT_SALES" | "COMING_SOON";
export interface PlanDisplay {
  display_name?: string;
  badge?: string | null;
  is_popular?: boolean;
  is_recommended?: boolean;
  show_in_pricing?: boolean;   // false hides a plan from GET /plans while it stays `active`
  sort_order?: number;
  category?: "individual" | "business" | "enterprise";
  highlight_color?: string | null;
  background_color?: string | null;
  border_color?: string | null;
  button_text?: string;
  cta?: PlanCTA;                // always render the CTA button off this, never off slug/name
  pricing?: { primary?: string; secondary?: string; savings_badge?: string };  // display strings only, never parsed
}

export interface Plan {
  id: string;                    // UUID
  slug: string;
  name: string;
  description: string | null;
  amount: number;                 // smallest currency unit (paise for INR — ₹1 = 100)
  currency: string;               // "INR"
  billing_interval: BillingInterval;
  trial_days: number;             // 0 = no trial
  limits: PlanLimits;
  features: PlanFeatures;
  allow_auto_subscription: boolean;   // enforced server-side by POST /checkout/order
  allow_manual_payment: boolean;      // enforced server-side by POST /checkout/order
  customizable: boolean;              // Enterprise-only marker; real rows are always false
  display: PlanDisplay;
  created_at: string;
}

// GET /plans's `plans` array — real rows (every `Plan` field present) plus
// two synthesized, non-purchasable entries (Free, Enterprise) with
// id/amount/currency/billing_interval/trial_days/created_at all null.
// `id: null` means "don't POST /checkout/order with this" — see §6.17.
export interface CatalogPlanEntry extends Omit<Plan, "id" | "amount" | "currency" | "billing_interval" | "trial_days" | "created_at"> {
  id: string | null;
  amount: number | null;
  currency: string | null;
  billing_interval: BillingInterval | null;
  trial_days: number | null;
}
export interface FeatureCatalogEntry { key: string; label: string; icon: string | null; }
export interface PlanCatalog { features: FeatureCatalogEntry[]; plans: CatalogPlanEntry[]; }

// Discriminated union on `checkout_type` — narrow on it before reading order_id/provider_subscription_id.
// Both variants open the same Checkout.js widget, just in a different mode — see §6.17.
export interface CheckoutOrderResult {
  checkout_type: "order";
  razorpay_key_id: string;
  plan: Plan;
  order_id: string;
  payment_id: string;    // Sendlo's own Payment UUID — poll GET /checkout/session/{payment_id} with this
  amount: number;
  currency: string;
}
export interface CheckoutSubscriptionResult {
  checkout_type: "subscription";
  razorpay_key_id: string;
  plan: Plan;
  subscription_id: string;
  provider_subscription_id: string;
  short_url: string;      // FALLBACK ONLY — do not redirect here by default, see §6.17
  status: "PENDING";
}
export type CheckoutResult = CheckoutOrderResult | CheckoutSubscriptionResult;

export interface CheckoutInput { plan_id: string; renewal_mode?: RenewalMode; }  // renewal_mode defaults to "AUTO"

export interface CheckoutVerifyInput {
  razorpay_payment_id: string;
  razorpay_signature: string;
  razorpay_order_id?: string;         // exactly one of these two, matching the checkout mode used
  razorpay_subscription_id?: string;
}

export interface CheckoutSessionResponse {
  state: CheckoutSessionState;
  payment: { id: string; amount: number; currency: string } | null;
  subscription: Subscription | null;
  failure_reason: string | null;
  retry_allowed: boolean;   // server-computed — never infer this from `state` yourself
}

export interface Subscription {
  id: string;
  plan_id: string;
  status: SubscriptionStatus;
  renewal_mode: RenewalMode;
  trial_end: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  grace_until: string | null;         // set while PAST_DUE and still within the grace window; null otherwise
  pending_plan_id: string | null;     // set by POST /subscription/change-plan with effective: "next_cycle"
  cancel_at_period_end: boolean;
  cancelled_at: string | null;
  short_url: string | null;           // AUTO only, fallback link — see CheckoutSubscriptionResult
  created_at: string;
  updated_at: string;
}

export interface SubscriptionCancelInput { cancel_at_period_end?: boolean; } // default true

export interface PlanChangeInput { plan_id: string; effective?: "immediate" | "next_cycle"; } // default "next_cycle"
export interface PlanChangeResult {
  effective: "immediate" | "next_cycle";
  subscription: Subscription | null;  // populated for "next_cycle"
  checkout: CheckoutResult | null;    // populated for "immediate"
}

export interface BillingStatus {
  payment_pending: boolean;
  subscription_status: SubscriptionStatus | "NONE";
  renewal_mode: RenewalMode | null;
  next_billing: string | null;
  plan: Plan | null;
}

export interface CurrentPlan {
  plan: string;   // display name, or "Free"
  limits: PlanLimits;
  features: PlanFeatures;
}

export interface Payment {
  id: string;
  plan_id: string;
  subscription_id: string | null;         // null for a pure one-time purchase
  provider_order_id: string | null;        // order_xxx — one-time checkout path only
  provider_payment_id: string | null;      // pay_xxx
  amount: number;
  currency: string;
  status: PaymentStatus;
  method: string | null;                    // "card" | "upi" | "netbanking" | "wallet" | ...
  error_code: string | null;
  error_description: string | null;
  captured_at: string | null;
  created_at: string;
}

export interface PaymentRetryResult {
  payment_id: string;         // the ORIGINAL failed payment — reference/audit only
  checkout: CheckoutResult;   // the new checkout — track via checkout's own payment_id
}

export interface Invoice {
  id: string;
  subscription_id: string | null;
  payment_id: string | null;
  provider_invoice_id: string;              // inv_xxx — Razorpay's id, stored verbatim
  provider_invoice_number: string | null;    // Razorpay's own numbering — Sendlo generates none of its own
  amount: number;
  currency: string;
  status: InvoiceStatus;
  invoice_url: string | null;               // Razorpay's own hosted invoice/receipt page
  issued_at: string | null;
  paid_at: string | null;
  created_at: string;
}
```

### 9.6a Payment-specific gaps and gotchas

- **No "update payment method" endpoint for an AUTO subscription.** A `PAST_DUE` AUTO subscription (a
  renewal charge failed) has no self-service remedy beyond waiting for Razorpay's automatic retries or
  cancelling and re-subscribing — do not design an "update card" screen against an endpoint that doesn't
  exist. A **MANUAL** subscription's equivalent remedy is `POST /subscription/manual-renew`, which does
  exist — check `renewal_mode` before deciding which UI to show.
- **`PAST_DUE` does not mean "access lost" the instant it happens** — check `grace_until` first; while
  it's still in the future the subscription remains fully entitled (`EntitlementChangedEvent
  .subscription_active` stays `true` server-side). Don't hard-gate UI on `status !== "PAST_DUE"` alone.
- **No plan-authoring API.** `GET /plans` is read-only; plan rows are seeded by a backend operational
  script (`payment-service/app/scripts/seed_plans.py`), not created through any endpoint. There is no
  admin UI concept here to build against either (consistent with
  [Chapter 1 §1.3](01-project-overview.md#13-authentication-model) — no admin role exists).
- **Two entries in `GET /plans`'s `plans` array are never checkoutable** — Free and Enterprise, both
  `id: null`. Never call `POST /checkout/order` with a `null` id; render `display.cta`/`display
  .button_text` instead ("Get Started" for Free, "Contact Sales" for Enterprise) and route accordingly.
- **Always render the plan action button off `display.cta`, never off `slug`/`name`.** A plan's identity
  (which tier, its marketing name) and its purchase behavior (`cta`) are deliberately decoupled — this is
  what lets an admin rename a plan or change its CTA independently, and what keeps the frontend free of
  `if slug === "enterprise"`-style branches.
- **`POST /checkout/order` can now 409 with `RenewalModeNotAllowed`** if the requested `renewal_mode`
  isn't permitted for the target plan (`Plan.allow_auto_subscription`/`allow_manual_payment`, from
  `GET /plans`). Check these two fields before deciding which checkout button(s) to show for a plan,
  rather than offering both unconditionally and letting the request fail.
- **`amount`/`currency` are never client-supplied** — `POST /checkout/order`'s request body is just
  `{ plan_id, renewal_mode? }`. Don't build a form that lets a user type a custom amount; there's no
  field for it and the backend would reject an unknown field.
- **No proration on an immediate plan change** — `POST /subscription/change-plan` with
  `effective: "immediate"` charges the new plan's **full price**, with no credit for unused time on the
  old plan. Don't build a proration-preview UI; there's no backend calculation to preview.
- **`GET /billing/health` is operational, not for the frontend** — unauthenticated, worker/Razorpay
  liveness only, documented in `payment-service/RUNBOOK.md`. Never call it from a product screen.
- **Entitlement is not currently enforced anywhere else.** See
  [Chapter 1 §1.6](01-project-overview.md#16-service-responsibilities-frontend-relevant-summary) — a
  `SubscriptionStatus` of `ACTIVE`/`TRIAL` does not currently unlock or restrict any automation-service
  behavior. Build the billing UI honestly (show real plan/subscription state) without implying a
  feature-gate relationship the backend doesn't enforce.

## `types/analytics.ts`

> Full field-by-field commentary: [`docs/frontend-integration/09-analytics-service.md` § Data models](../frontend-integration/09-analytics-service.md#data-models).
> These interfaces are copied verbatim from there — kept in sync with `analytics-service`'s actual
> response shapes, not invented against a generic analytics-product brief.

```ts
type Period =
  | "today" | "yesterday" | "last_7_days" | "last_30_days"
  | "this_week" | "last_week" | "this_month" | "last_month" | "custom";

interface MetricBlock {
  value: number | null;
  previous_period: number | null;
  growth_pct: number | null; // null = render "New"/"—", never 0%
}

interface TrendPoint { date: string; value: number; } // one per calendar day, zero-filled, never sparse

interface OverviewResponse {
  messages_sent: MetricBlock;
  automation_executions: MetricBlock;
  workflow_completions: MetricBlock;
  workflow_failures: MetricBlock;
  followers_count: MetricBlock;   // gauge — latest-in-period value, never summed
  media_count: MetricBlock;       // gauge
  workflow_completion_rate_pct: number | null;
}

interface MessagingResponse {
  messages_sent: MetricBlock;
  trend: TrendPoint[];
  by_channel_account: { channel_account_id: string; value: number }[]; // [] when channel_account_id filter is set
}

interface EngagementResponse {
  automation_executions: MetricBlock;
  workflow_completions: MetricBlock;
  workflow_failures: MetricBlock;
  trend: TrendPoint[]; // automation_executions only
}

interface AutomationAnalyticsResponse {
  workflow_completions: number; // bare number here — NOT a MetricBlock, unlike every other endpoint
  workflow_failures: number;
  completion_rate_pct: number | null;
  trend_completions: TrendPoint[];
  trend_failures: TrendPoint[];
}

interface FollowersResponse {
  current_followers: number | null; // null = no data point yet, render an empty state not 0
  followers_gained: number | null;
  growth_pct: number | null; // earliest-vs-latest IN period — different basis than every other endpoint
  trend: TrendPoint[];
  by_channel_account: { channel_account_id: string; value: number }[];
}

interface ContentResponse {
  automation_executions: number;
  workflow_completions: number;
  by_channel_account: { channel_account_id: string; value: number }[]; // aggregate only, no per-post rank
}

interface ConversionsResponse {
  automations_triggered: number;
  messages_sent: number;
  trigger_to_send_rate_pct: number | null; // shallow 2-stage funnel, no click-level step
}

interface MetricDefinition {
  name: string; description: string; formula: string; source: string;
  dimensions: string[];
  aggregation: "count" | "sum" | "gauge" | "ratio" | "distinct_count";
  update_frequency: string;
  audience: "admin" | "creator" | "both"; // MUST filter out "admin" before rendering creator-facing UI
}
type MetricDefinitions = Record<string, MetricDefinition>;

// POST /api/v1/analytics/events — exactly these nine event_name values are accepted; anything else
// rejects the WHOLE batch with 422.
type ClientEventName =
  | "screen_view" | "feature_opened" | "button_clicked"
  | "onboarding_started" | "onboarding_completed" | "settings_changed"
  | "checkout_started" | "analytics_page_opened" | "filter_used";

interface ClientEventIn {
  event_name: ClientEventName;
  occurred_at?: string;              // ISO 8601; defaults server-side to receipt time if omitted
  platform: "web" | "ios" | "android";
  properties?: Record<string, unknown>;
}
interface ClientEventBatchIn { events: ClientEventIn[]; } // max 50 per request
interface ClientEventBatchResponse { accepted: number; stored: number; }
```

### 9.6b Analytics-specific gaps and gotchas

- **`GET /automation` breaks the `MetricBlock` pattern.** Every other analytics endpoint wraps a metric
  in `{value, previous_period, growth_pct}`; this one endpoint returns bare `number`s for
  `workflow_completions`/`workflow_failures`. Don't feed this response through a generic
  `<KpiTile block={...} />` component built for `MetricBlock` without adapting it.
- **`FollowersResponse.growth_pct` is not comparable to every other endpoint's `growth_pct`** — it's
  earliest-vs-latest *inside* the period, not vs. the preceding period. Don't average/sum growth
  percentages across tabs as if they all mean "vs. last period."
- **No `channel` (as opposed to `channel_account_id`) filter exists on any creator route.** Only
  `GET /platform-analytics/channels` (internal/admin-only) breaks down by `channel`.
- **`MetricDefinitions` is not pre-filtered by the backend.** Always filter `audience !== "admin"`
  client-side before using an entry to label creator-facing UI — the dictionary includes `mrr`, `dau`,
  `wau`, `mau`, and every revenue metric even though no creator endpoint ever returns their values.
- **No TypeScript interface is defined here for platform analytics** (`PlatformUsersResponse`,
  `PlatformRevenueResponse`, etc.) beyond what's in
  [Chapter 9](../frontend-integration/09-analytics-service.md#data-models) — deliberately, since this
  app must never call that surface. If an Admin Panel frontend is ever built in a separate codebase, it
  should copy those interfaces from Chapter 9, not from here.

## `types/usage.ts`

> Full contract: [`docs/frontend-integration/10-usage-service.md`](../frontend-integration/10-usage-service.md).

```ts
// Only these 4 metrics are ever queryable via GET /usage — the other 5 plan-limit metrics
// (accounts, automations, workflow_steps, message_templates, active_workflows) have no summary
// endpoint at all; derive them from a list endpoint's array length + GET /plans/current's `limits`.
type QueryableUsageMetric = "monthly_messages" | "monthly_dm" | "monthly_comments" | "automation_runs";

interface UsageMetricSummary {
  metric: QueryableUsageMetric;
  label: string;               // human-readable, e.g. "Direct Messages" — safe to render directly
  unit: string;                // e.g. "messages", "runs"
  used: number;
  limit: number;                // -1 = unlimited — render as "Unlimited", never a literal -1
  remaining: number;            // -1 = unlimited; otherwise max(limit - used, 0), pre-computed server-side
  period_start: string;         // ISO 8601 — always the 1st of the current UTC calendar month
  period_end: string;           // ISO 8601 — always the 1st of next UTC calendar month
}
type UsageSummaryResponse = UsageMetricSummary[]; // GET /usage — always exactly 4 entries, never empty/404

// The 403 body every plan-limit rejection returns, across every service (POST /automation,
// POST /message-templates, POST .../workflow, and the GET /oauth/callback JSON-equivalent redirect
// reason `account_limit_reached`). NOTE: no `code` field — this is the one exception to this
// handbook's "check error.code first" rule (Chapter 10).
interface UsageLimitErrorDetail {
  field: string;                 // the metric key that was hit — one of the 9 registry keys
  message: "limit_exceeded";
  limit: number;
  current: number;
}
function isUsageLimitError(error: ApiError): boolean {
  return error.status === 403 && (error.errors?.[0] as UsageLimitErrorDetail | undefined)?.message === "limit_exceeded";
}
```

### 9.6c Usage-specific gaps and gotchas

- **Only 4 of the platform's 9 plan-limit metrics are ever readable through any API.** The other 5
  (resource counts: `accounts`, `automations`, `workflow_steps`, `message_templates`,
  `active_workflows`) have zero summary endpoints — you already have what you need from
  `GET /accounts`/`GET /automation`/`GET /message-templates`'s array lengths plus
  `GET /plans/current`'s `limits` object (payment-service, [Chapter 5](05-api-integration-guide.md)).
  `active_workflows` specifically has no proactive count source at all today (no "list my active
  workflows across every automation" endpoint) — you'd only learn you're at that limit reactively, via
  the `403` on your next workflow-activation attempt.
- **The plan-limit `403` never has `errors[0].code`.** Detect it via
  `errors[0].message === "limit_exceeded"` instead — see `isUsageLimitError` above. Don't reuse your
  capability-gate error-code switch (Chapter 10 §10.2) for this; it's a structurally different error.
- **Three metrics never produce a live, catchable error at all** — `monthly_dm`, `monthly_comments`,
  `automation_runs` are enforced inside async background workers (instagram-service's send executors,
  automation-service's comment consumer), never on a request your app makes. `GET /usage` is the *only*
  way a creator learns they're near/at these three limits — there is no "your automation didn't fire
  because you're out of quota" signal anywhere else in the product.
- **`monthly_dm`/`monthly_comments` are sub-breakdowns of `monthly_messages`**, consumed together
  atomically — a creator can be blocked by the shared `monthly_messages` pool while still having
  headroom on the specific sub-metric they were using. Don't present the three as independent siblings.
- **Usage periods are UTC calendar months, not the subscription's billing-cycle date.** Don't source a
  "resets in N days" countdown from `payment-service`'s `next_billing` for this data — use `period_end`
  from `GET /usage` itself.

## 9.7 Known gaps between the JWT/DB model and what `GET /me` exposes

- **No `has_credential` boolean.** The backend's capability gate asks whether the account has a verified phone, Google or
  Apple. `GET /me` shows all three (`phone_verified`, `google_linked`, `apple_linked`), so derive it if you need it. See
  [Chapter 7 §7.4](07-state-management.md#74-onboarding--capability-state--derived-never-fetched-or-stored-directly).
- **No `name` update field anywhere.** `User.name` is set once at registration and is not editable via
  any endpoint — do not add an `updateName` input type; see [Chapter 18](18-not-implemented.md).
- **`MessageDelivery` (who got DM'd, when, with what) has no API-exposed TypeScript interface** — it
  exists as a backend-internal table with no endpoint returning it to the frontend today. Do not model
  it in `types/` unless/until an endpoint is added; see
  [Chapter 18](18-not-implemented.md#delivery-historydm-log).
