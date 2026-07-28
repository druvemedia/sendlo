# 9. TypeScript Models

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
  email: string;
  phone: string | null;
  is_active: boolean;
  email_verified: boolean;
  phone_verified: boolean;
  google_linked: boolean;
  created_at: string;         // ISO 8601
}
// NOTE: there is no `has_password`/`has_credential` field here. See §9.7 below.

export interface Session {
  id: string;                             // UUID — also the JWT `sid` claim for that device
  device_name: string | null;
  browser: string | null;
  os: string | null;
  login_method: "EMAIL_PASSWORD" | "PHONE_PASSWORD" | "GOOGLE";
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
  next_step: "verify_otp" | "add_missing_identifier" | "set_password";
}

// --- Request input types ---
export interface RegisterStartInput { name: string; email?: string; phone?: string; }
export interface RegisterResendOtpInput { registration_id: string; channel: "email" | "phone"; }
export interface RegisterVerifyOtpInput { registration_id: string; channel: "email" | "phone"; code: string; }
export interface RegisterAddIdentifierInput { registration_id: string; email?: string; phone?: string; }
export interface RegisterSetPasswordInput { registration_id: string; password: string; device_id?: string; device_name?: string; }
export interface LoginInput { identifier: string; password: string; device_id?: string; device_name?: string; }
export interface GoogleCallbackInput { code: string; redirect_uri?: string; device_id?: string; device_name?: string; }
export interface ForgotPasswordInput { identifier: string; }
export interface ResetPasswordInput { identifier: string; code: string; new_password: string; }
export interface ChangePasswordInput { current_password: string; new_password: string; }
export interface ChangeEmailStartInput { new_email: string; }
export interface ChangePhoneStartInput { new_phone: string; }
export interface VerifyCodeInput { code: string; }
```

## `types/instagram.ts`

```ts
export type InstagramAccountType = "BUSINESS" | "MEDIA_CREATOR" | "PERSONAL";

export interface InstagramAccount {
  id: string;                              // UUID — pass as `instagram_account_id` when creating an automation
  instagram_user_id: string;
  facebook_page_id: string;
  username: string | null;
  account_type: InstagramAccountType | null;
  connected: boolean;
  token_expires_at: string | null;
  created_at: string;
}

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
```

## `types/automation.ts`

```ts
export type MatchType = "EXACT" | "CONTAINS" | "STARTS_WITH" | "ENDS_WITH" | "REGEX";

export interface Automation {
  id: string;
  user_id: string;
  instagram_account_id: string;
  trigger_type: string;               // always "COMMENT" today
  keyword: string;
  match_type: MatchType;
  message_template: string;
  link: string | null;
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
  keyword: string;
  match_type?: MatchType;                 // default CONTAINS
  message_template: string;
  link?: string | null;
  priority?: number;                       // default 0
  cooldown_seconds?: number;               // default 0
  max_triggers_per_user?: number | null;
  dry_run?: boolean;                       // default false
}

// All fields optional. Only include fields you actually intend to change —
// `link: null` / `max_triggers_per_user: null` explicitly CLEAR those fields.
export interface AutomationUpdateInput {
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

## 9.7 Known gaps between the JWT/DB model and what `GET /me` exposes

- **No `has_password` / `has_credential` boolean.** The backend's capability gate checks
  `password_hash is not None OR google_id is not None` server-side, but only the Google half
  (`google_linked`) is visible via `GET /me`. Do not invent this field on the `User` interface — if you
  need to reason about it client-side, treat a successful password-based login as proof a password
  exists, and otherwise rely on the `403 PASSWORD_NOT_SET` response as the authoritative signal (see
  [Chapter 7 §7.4](07-state-management.md#74-onboarding--capability-state--derived-never-fetched-or-stored-directly)).
- **No `name` update field anywhere.** `User.name` is set once at registration and is not editable via
  any endpoint — do not add an `updateName` input type; see [Chapter 18](18-not-implemented.md).
- **`MessageDelivery` (who got DM'd, when, with what) has no API-exposed TypeScript interface** — it
  exists as a backend-internal table with no endpoint returning it to the frontend today. Do not model
  it in `types/` unless/until an endpoint is added; see
  [Chapter 18](18-not-implemented.md#delivery-historydm-log).
