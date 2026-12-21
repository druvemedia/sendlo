# 8. API Layer

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

This chapter gives complete, ready-to-adapt implementations for every file in `api/` and `services/`
from [Chapter 2's folder structure](02-frontend-architecture.md#22-recommended-folder-structure). These
are framework-agnostic `fetch`-based examples — swap in `axios`/`ky` if your team prefers, but keep the
same **layering and responsibilities**.

## 8.1 `types/envelope.ts` — the shape every response shares

```ts
export interface ApiErrorDetail {
  code?: string;     // present for AppException-raised errors (401/403/404/409/429/502)
  field?: string;     // present for Pydantic request-validation errors (422)
  message: string;
  type?: string;
}

export interface ApiResponseMetadata {
  request_id: string | null;
  page: number | null;
  page_size: number | null;
  total: number | null;
}

export interface ApiEnvelope<T> {
  success: boolean;
  message: string;
  data: T | null;
  errors: ApiErrorDetail[];
  metadata: ApiResponseMetadata | null;
}
```

## 8.2 `services/error.ts` — one typed error class for the whole app

```ts
import { ApiErrorDetail } from "../types/envelope";

export class ApiError extends Error {
  readonly status: number;
  readonly errors: ApiErrorDetail[];
  readonly requestId: string | null;

  constructor(status: number, message: string, errors: ApiErrorDetail[], requestId: string | null) {
    super(message);
    this.status = status;
    this.errors = errors;
    this.requestId = requestId;
  }

  /** The machine-readable code from an AppException-style error, if present. */
  get code(): string | undefined {
    return this.errors[0]?.code;
  }

  /** True for the five capability-gate 403 codes — see Chapter 4 §4.11. */
  get isCapabilityError(): boolean {
    return (
      this.status === 403 &&
      [
        "EMAIL_NOT_VERIFIED",
        "PHONE_NOT_VERIFIED",
        "PASSWORD_NOT_SET",
        "INSTAGRAM_NOT_CONNECTED",
        "INSTAGRAM_RECONNECT_REQUIRED",
      ].includes(this.code ?? "")
    );
  }

  /** True for any refresh/session-terminal failure that must trigger a hard logout. */
  get isSessionTerminal(): boolean {
    return this.status === 401;
  }
}
```

## 8.3 `services/refresh.ts` — the single-flight refresh mutex

This is the single most important piece of correctness code in the whole app — see
[Chapter 4 §4.7](04-authentication-guide.md#47-token-refresh-rotation-and-reuse-detection) for *why* a
race here silently logs users out.

```ts
import { useAuthStore } from "../store/authStore";
import { env } from "../config/env";
import { ApiError } from "./error";

interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: "bearer";
  expires_in: number;
}

let inFlightRefresh: Promise<TokenResponse> | null = null;

async function requestRefresh(refreshToken: string): Promise<TokenResponse> {
  const res = await fetch(`${env.authApiUrl}/auth/refresh`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: refreshToken }),
  });
  const envelope = await res.json();
  if (!res.ok || !envelope.success) {
    throw new ApiError(res.status, envelope.message, envelope.errors ?? [], res.headers.get("X-Request-ID"));
  }
  return envelope.data as TokenResponse;
}

/**
 * Ensures the access token is fresh, refreshing at most once even if called
 * concurrently from multiple in-flight requests. On any failure, clears the
 * auth store (hard logout) and re-throws — callers should let this propagate
 * to a top-level handler that redirects to the login screen.
 */
export async function ensureFreshAccessToken(expiryBufferMs = 60_000): Promise<string> {
  const { accessToken, refreshToken, setTokens, clear } = useAuthStore.getState();
  if (!refreshToken) throw new ApiError(401, "Not authenticated", [], null);

  if (accessToken && !isExpiringSoon(accessToken, expiryBufferMs)) {
    return accessToken;
  }

  if (!inFlightRefresh) {
    inFlightRefresh = requestRefresh(refreshToken)
      .then((tokens) => {
        setTokens(tokens);
        return tokens;
      })
      .catch((err) => {
        clear();
        throw err;
      })
      .finally(() => {
        inFlightRefresh = null;
      });
  }

  const tokens = await inFlightRefresh;
  return tokens.access_token;
}

function isExpiringSoon(jwt: string, bufferMs: number): boolean {
  try {
    const [, payloadB64] = jwt.split(".");
    const payload = JSON.parse(atob(payloadB64.replace(/-/g, "+").replace(/_/g, "/")));
    return payload.exp * 1000 - Date.now() < bufferMs;
  } catch {
    return true; // unparsable token — treat as expiring, force a refresh attempt
  }
}
```

> Decoding the JWT client-side here is **only** to read the `exp` claim for proactive-refresh timing —
> never use a client-side decode to make authorization decisions (see
> [Chapter 1 §1.3](01-project-overview.md#13-authentication-model)).

## 8.4 `services/interceptor.ts` — the one place every authenticated call goes through

```ts
import { ensureFreshAccessToken } from "./refresh";
import { ApiError } from "./error";
import { ApiEnvelope } from "../types/envelope";

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  auth?: boolean; // defaults to true — set false for public endpoints (login, register, refresh itself)
  headers?: Record<string, string>; // endpoint-specific extras, e.g. payment.ts's `Idempotency-Key`
}

export async function apiRequest<T>(baseUrl: string, path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, auth = true, headers: extraHeaders } = options;

  const headers: Record<string, string> = { "Content-Type": "application/json", ...extraHeaders };
  if (auth) {
    const token = await ensureFreshAccessToken();
    headers.Authorization = `Bearer ${token}`;
  }

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (networkErr) {
    throw new ApiError(0, "Network request failed", [], null);
  }

  const requestId = response.headers.get("X-Request-ID");
  let envelope: ApiEnvelope<T>;
  try {
    envelope = await response.json();
  } catch {
    throw new ApiError(response.status, "Malformed server response", [], requestId);
  }

  if (!response.ok || !envelope.success) {
    const error = new ApiError(response.status, envelope.message, envelope.errors ?? [], requestId);

    // Exactly one reactive retry on a genuine 401 from a business endpoint (not /refresh itself,
    // which has its own terminal-failure handling in refresh.ts) — absorbs clock skew / a missed
    // proactive refresh window. Never loop.
    if (auth && response.status === 401 && !(options as any)._retried) {
      const token = await ensureFreshAccessToken(0); // force a refresh attempt
      return apiRequest<T>(baseUrl, path, { ...options, _retried: true } as RequestOptions & { _retried: boolean });
    }

    throw error;
  }

  return envelope.data as T;
}
```

## 8.5 `api/auth.ts`

```ts
import { apiRequest } from "../services/interceptor";
import { env } from "../config/env";
import {
  User, Session, LoginHistoryEntry, TokenResponse, RegistrationStep,
} from "../types/auth";

const BASE = env.authApiUrl;

export const auth = {
  phoneStart: (input: { phone: string }) =>
    apiRequest<null>(BASE, "/auth/phone/start", { method: "POST", body: input, auth: false }),

  phoneVerify: (input: { phone: string; code: string; device_id?: string; device_name?: string }) =>
    apiRequest<TokenResponse>(BASE, "/auth/phone/verify", { method: "POST", body: input, auth: false }),

  // register* and *LoginCode below: older clients only (01-authentication.md §3).
  registerStart: (input: { name: string; phone: string }) =>
    apiRequest<RegistrationStep>(BASE, "/auth/register/start", { method: "POST", body: input, auth: false }),

  registerResendOtp: (input: { registration_id: string; channel: "email" | "phone" }) =>
    apiRequest<null>(BASE, "/auth/register/resend-otp", { method: "POST", body: input, auth: false }),

  registerVerifyOtp: (input: { registration_id: string; channel: "email" | "phone"; code: string }) =>
    apiRequest<RegistrationStep>(BASE, "/auth/register/verify-otp", { method: "POST", body: input, auth: false }),

  registerAddIdentifier: (input: { registration_id: string; email: string }) =>
    apiRequest<null>(BASE, "/auth/register/add-identifier", { method: "POST", body: input, auth: false }),

  registerComplete: (input: { registration_id: string; device_id?: string; device_name?: string }) =>
    apiRequest<TokenResponse>(BASE, "/auth/register/complete", { method: "POST", body: input, auth: false }),

  requestLoginCode: (input: { phone: string }) =>
    apiRequest<null>(BASE, "/auth/login/otp/request", { method: "POST", body: input, auth: false }),

  verifyLoginCode: (input: { phone: string; code: string; device_id?: string; device_name?: string }) =>
    apiRequest<TokenResponse>(BASE, "/auth/login/otp/verify", { method: "POST", body: input, auth: false }),

  requestRecovery: (input: { email: string }) =>
    apiRequest<null>(BASE, "/auth/recovery/request", { method: "POST", body: input, auth: false }),

  verifyRecovery: (input: { email: string; code: string }) =>
    apiRequest<{ recovery_token: string; expires_in: number }>(BASE, "/auth/recovery/verify", { method: "POST", body: input, auth: false }),

  requestRecoveryPhone: (input: { recovery_token: string; phone: string }) =>
    apiRequest<null>(BASE, "/auth/recovery/phone/request", { method: "POST", body: input, auth: false }),

  verifyRecoveryPhone: (input: { recovery_token: string; code: string; device_id?: string; device_name?: string }) =>
    apiRequest<TokenResponse>(BASE, "/auth/recovery/phone/verify", { method: "POST", body: input, auth: false }),

  requestStepUp: () =>
    apiRequest<{ channel: "phone" | "email"; destination: string }>(BASE, "/auth/step-up/request", { method: "POST" }),

  googleCallback: (input: { code: string; redirect_uri?: string; device_id?: string; device_name?: string }) =>
    apiRequest<TokenResponse>(BASE, "/auth/google/callback", { method: "POST", body: input, auth: false }),

  googleUnlink: () => apiRequest<null>(BASE, "/auth/google/unlink", { method: "POST" }),

  changeEmailStart: (input: { new_email: string; otp_code?: string }) =>
    apiRequest<null>(BASE, "/auth/email/change/start", { method: "POST", body: input }),

  changeEmailVerify: (input: { code: string }) =>
    apiRequest<null>(BASE, "/auth/email/change/verify", { method: "POST", body: input }),

  changePhoneStart: (input: { new_phone: string; otp_code?: string }) =>
    apiRequest<null>(BASE, "/auth/phone/change/start", { method: "POST", body: input }),

  changePhoneVerify: (input: { code: string }) =>
    apiRequest<null>(BASE, "/auth/phone/change/verify", { method: "POST", body: input }),

  getSessions: () => apiRequest<Session[]>(BASE, "/auth/sessions"),

  revokeAllSessions: () => apiRequest<null>(BASE, "/auth/sessions/revoke-all", { method: "POST" }),

  getLoginHistory: () => apiRequest<LoginHistoryEntry[]>(BASE, "/auth/login-history"),

  logout: () => apiRequest<null>(BASE, "/auth/logout", { method: "POST" }),

  getMe: () => apiRequest<User>(BASE, "/auth/me"),
};
```

## 8.6 `api/instagram.ts`

```ts
import { apiRequest } from "../services/interceptor";
import { env } from "../config/env";
import {
  InstagramAccount, InstagramStatus, ConnectResponse,
  CreatorMedia, MediaListResult, MediaSyncResult, MediaListParams,
} from "../types/instagram";

const BASE = env.instagramApiUrl;

export const instagram = {
  connect: () => apiRequest<ConnectResponse>(BASE, "/oauth/connect", { method: "POST" }),

  // GET /oauth/callback is called from your redirect/deep-link page, not from a mutation hook —
  // see Chapter 5. It is unauthenticated by design.
  handleCallback: (query: { code?: string; state?: string; error?: string; error_description?: string }) => {
    const params = new URLSearchParams(query as Record<string, string>).toString();
    return apiRequest<InstagramAccount | { error: string; error_description: string | null } | null>(
      BASE, `/oauth/callback?${params}`, { auth: false }
    );
  },

  listAccounts: () => apiRequest<InstagramAccount[]>(BASE, "/accounts"),

  disconnect: (accountId: string) =>
    apiRequest<null>(BASE, `/accounts/${accountId}/disconnect`, { method: "POST" }),

  getStatus: () => apiRequest<InstagramStatus>(BASE, "/instagram/status"),

  // --- new ---
  refreshProfile: (accountId: string) =>
    apiRequest<InstagramAccount>(BASE, `/accounts/${accountId}/refresh-profile`, { method: "POST" }),

  syncMedia: (accountId: string) =>
    apiRequest<MediaSyncResult>(BASE, `/accounts/${accountId}/media/sync`, { method: "POST" }),

  listMedia: (accountId: string, { limit = 25, offset = 0 }: MediaListParams = {}) =>
    apiRequest<MediaListResult>(BASE, `/accounts/${accountId}/media?limit=${limit}&offset=${offset}`),

  getMedia: (mediaId: string) => apiRequest<CreatorMedia>(BASE, `/media/${mediaId}`),
};
```

## 8.7 `api/automation.ts`

```ts
import { apiRequest } from "../services/interceptor";
import { env } from "../config/env";
import {
  Automation, AutomationCreateInput, AutomationUpdateInput,
  MessageTemplate, MessageTemplateCreateInput, MessageTemplateUpdateInput,
} from "../types/automation";

const BASE = env.automationApiUrl; // or `${env.apiBaseUrl}/api/v1` if using the single-gateway config
                                     // from Chapter 3 §3.4 Option A — see the note below.

export const automation = {
  create: (input: AutomationCreateInput) =>
    apiRequest<Automation>(BASE, "/automation", { method: "POST", body: input }),

  list: () => apiRequest<Automation[]>(BASE, "/automation"),

  get: (id: string) => apiRequest<Automation>(BASE, `/automation/${id}`),

  update: (id: string, input: AutomationUpdateInput) =>
    apiRequest<Automation>(BASE, `/automation/${id}`, { method: "PATCH", body: input }),

  remove: (id: string) => apiRequest<null>(BASE, `/automation/${id}`, { method: "DELETE" }),

  // --- message templates (new, not capability-gated) ---
  createTemplate: (input: MessageTemplateCreateInput) =>
    apiRequest<MessageTemplate>(BASE, "/message-templates", { method: "POST", body: input }),

  listTemplates: () => apiRequest<MessageTemplate[]>(BASE, "/message-templates"),

  getTemplate: (id: string) => apiRequest<MessageTemplate>(BASE, `/message-templates/${id}`),

  updateTemplate: (id: string, input: MessageTemplateUpdateInput) =>
    apiRequest<MessageTemplate>(BASE, `/message-templates/${id}`, { method: "PATCH", body: input }),

  deleteTemplate: (id: string) => apiRequest<null>(BASE, `/message-templates/${id}`, { method: "DELETE" }),
};
```

## 8.7a `api/payment.ts`

```ts
import { apiRequest } from "../services/interceptor";
import { env } from "../config/env";
import {
  Plan, CheckoutInput, CheckoutResult, Subscription, SubscriptionCancelInput, Payment, Invoice,
} from "../types/payment";

const BASE = env.paymentApiUrl; // or `${env.apiBaseUrl}/api/v1` — see the note below.

export const payment = {
  listPlans: () => apiRequest<Plan[]>(BASE, "/plans"),

  getPlan: (id: string) => apiRequest<Plan>(BASE, `/plans/${id}`),

  createCheckout: ({ planId, idempotencyKey }: { planId: string; idempotencyKey: string }) =>
    apiRequest<CheckoutResult>(BASE, "/checkout/order", {
      method: "POST",
      body: { plan_id: planId } satisfies CheckoutInput,
      headers: { "Idempotency-Key": idempotencyKey },
    }),

  getSubscription: () => apiRequest<Subscription>(BASE, "/subscription"),

  cancelSubscription: (input: SubscriptionCancelInput) =>
    apiRequest<Subscription>(BASE, "/subscription/cancel", { method: "POST", body: input }),

  resumeSubscription: () => apiRequest<Subscription>(BASE, "/subscription/resume", { method: "POST" }),

  listPayments: () => apiRequest<Payment[]>(BASE, "/payments"),

  getPayment: (id: string) => apiRequest<Payment>(BASE, `/payments/${id}`),

  listInvoices: () => apiRequest<Invoice[]>(BASE, "/invoices"),
};
```

> `createCheckout` needs a `headers` option on `apiRequest`/`RequestOptions` (§8.4) beyond what's shown
> there — extend `RequestOptions` with an optional `headers?: Record<string, string>` merged into the
> request, since `Idempotency-Key` is endpoint-specific, not a universal header every call needs.

### A note on base URLs across all four `api/*.ts` files

Every `BASE` constant above assumes **Option B** from [Chapter 3 §3.1](03-environment-setup.md#31-what-the-frontend-needs-to-know)
(one env var per service). If your team adopted **Option A** (single Nginx gateway base URL,
recommended — see [Chapter 1 §1.2](01-project-overview.md#12-system-architecture)), replace every
`BASE` constant in this chapter with `` `${env.apiBaseUrl}/api/v1` `` instead — the relative paths
passed to `apiRequest` (`/auth/login`, `/plans`, `/automation`, etc.) do not change either way, since
Nginx proxies every path verbatim with zero rewriting.

## 8.8 Best practices for this layer

- **`api/*.ts` files never import React, React Query, or Zustand.** They are pure functions callable
  from a test file, a script, or a future non-React platform port with zero changes.
- **Every function signature mirrors the backend contract exactly** — field names, optionality, and
  nesting match [Chapter 5](05-api-integration-guide.md) and [Chapter 9](09-typescript-models.md)
  verbatim. Do not rename fields "to be more idiomatic" in this layer — do that transformation (if you
  want it at all) in the hook layer, so the `api/` layer stays a trustworthy 1:1 mirror of the actual
  wire contract.
- **Auth is opt-out, not opt-in** (`auth = true` default in `apiRequest`) — this makes forgetting to
  attach a token the *unusual* case, not the common one, since the large majority of Sendlo's endpoints
  require it.
- **Never catch `ApiError` inside `api/*.ts`** — let it propagate to the calling hook, which is where
  UI-specific handling (toast, inline field error, capability-gate routing) belongs. See
  [Chapter 10](10-error-handling.md).
- **`GET /oauth/callback` is the one endpoint you should be suspicious of a generic "throw on non-2xx"
  wrapper for** — it is always HTTP 200 regardless of outcome (see
  [Chapter 5](05-api-integration-guide.md#get-oauthcallback)), so `apiRequest` will never throw for it;
  the caller must inspect the resolved value's shape instead.
