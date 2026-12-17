# 13. React Query Guide

## 13.1 Query keys

```ts
// hooks/queryKeys.ts
export const qk = {
  me: ["auth", "me"] as const,
  sessions: ["auth", "sessions"] as const,
  loginHistory: ["auth", "login-history"] as const,
  instagramStatus: ["instagram", "status"] as const,
  instagramAccounts: ["instagram", "accounts"] as const,
  automations: ["automation", "list"] as const,
  automation: (id: string) => ["automation", "detail", id] as const,
  plans: ["payment", "plans"] as const,
  subscription: ["payment", "subscription"] as const,
  payments: ["payment", "payments"] as const,
  invoices: ["payment", "invoices"] as const,
  media: (accountId: string, offset: number) => ["instagram", "media", accountId, offset] as const,
  mediaDetail: (mediaId: string) => ["instagram", "media", "detail", mediaId] as const,
  templates: ["automation", "templates", "list"] as const,
  template: (id: string) => ["automation", "templates", "detail", id] as const,
};
```

Every hook in this chapter imports from this single file — never inline a query key array at the call
site, or invalidation from a different file will silently miss it.

## 13.2 Per-query cache/stale/retry policy

| Query key | `staleTime` | `retry` | Special behavior |
|---|---|---|---|
| `qk.me` | 5 min | 1 | |
| `qk.sessions` | 0 | 1 | Always refetch on screen focus |
| `qk.loginHistory` | 60s | 1 | |
| `qk.instagramStatus` | 0 | 1 | Conditional polling — see §13.3 |
| `qk.instagramAccounts` | 30s | 1 | |
| `qk.automations` | 30s | 1 | |
| `qk.automation(id)` | 30s | 1 | |
| `qk.plans` | 5 min | 1 | Rarely changes — no plan-authoring API exists at all |
| `qk.subscription` | 0 while on a billing screen; 30s elsewhere | `retry` disabled for 404 (see below) | Poll briefly right after a checkout widget closes (§13.3-style conditional refetch) |
| `qk.payments` | 30s (0 briefly after checkout, same reasoning) | 1 | |
| `qk.invoices` | 60s | 1 | |
| `qk.media(accountId, offset)` | 30s | 1 | The one genuinely paginated query in the app — see §13.2a |
| `qk.templates` | 30s | 1 | |

All **mutations** (login, register steps, OTP, email/phone change, automation create/update/
delete, Instagram connect/disconnect) use `retry: false` — see
[Chapter 1](01-project-overview.md) and [Chapter 11](11-loading-states.md#116-retry-offline-and-slow-network)
for why blind auto-retry on a mutation is unsafe in this API (OTP sends, brute-force windows, duplicate
side effects).

## 13.2a Real pagination: `GET /accounts/{id}/media`

Every other list query in this app is unpaginated (see
[Chapter 18 §18.13](18-not-implemented.md#1813-pagination-all-lists)) — `qk.media(accountId, offset)`
is the one exception. Use real offset-based pagination or infinite scroll (`useInfiniteQuery` with
`getNextPageParam` computed from `total`/`items.length`) specifically here; don't extend this pattern
to any other list in the app.

## 13.3 Full hook catalog

```ts
// --- auth ---
function useMe() {
  return useQuery({ queryKey: qk.me, queryFn: auth.getMe, staleTime: 5 * 60_000 });
}

function useSessions() {
  return useQuery({ queryKey: qk.sessions, queryFn: auth.getSessions, staleTime: 0 });
}

function useLoginHistory() {
  return useQuery({ queryKey: qk.loginHistory, queryFn: auth.getLoginHistory, staleTime: 60_000 });
}

function useRequestLoginCode() {
  return useMutation({ mutationFn: auth.requestLoginCode, retry: false });
}

function useVerifyLoginCode() {
  const setTokens = useAuthStore((s) => s.setTokens);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.verifyLoginCode,
    retry: false,
    onSuccess: (tokens) => { setTokens(tokens); qc.invalidateQueries({ queryKey: qk.me }); },
  });
}

function useRegisterStart() {
  const start = useRegistrationStore((s) => s.start);
  return useMutation({
    mutationFn: auth.registerStart,
    retry: false,
    onSuccess: (data) => start({ registrationId: data.registration_id, pendingChannel: "phone" }),
  });
}

function useRegisterResendOtp() {
  return useMutation({ mutationFn: auth.registerResendOtp, retry: false });
}

function useRegisterVerifyOtp() {
  const setStep = useRegistrationStore((s) => s.setStep);
  return useMutation({
    mutationFn: auth.registerVerifyOtp,
    retry: false,
    onSuccess: (data) => setStep(data.next_step),
  });
}

function useRegisterAddIdentifier() {
  const setPendingChannel = useRegistrationStore((s) => s.setPendingChannel);
  return useMutation({
    mutationFn: auth.registerAddIdentifier,
    retry: false,
    onSuccess: () => setPendingChannel("email"),
  });
}

function useRegisterComplete() {
  const setTokens = useAuthStore((s) => s.setTokens);
  const reset = useRegistrationStore((s) => s.reset);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.registerComplete,
    retry: false,
    onSuccess: (tokens) => { setTokens(tokens); reset(); qc.invalidateQueries({ queryKey: qk.me }); },
  });
}

function useGoogleCallback() {
  const setTokens = useAuthStore((s) => s.setTokens);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.googleCallback,
    retry: false,
    onSuccess: (tokens) => { setTokens(tokens); qc.invalidateQueries({ queryKey: qk.me }); },
  });
}

function useGoogleUnlink() {
  const qc = useQueryClient();
  return useMutation({ mutationFn: auth.googleUnlink, onSuccess: () => qc.invalidateQueries({ queryKey: qk.me }) });
}

function useRequestRecovery() { return useMutation({ mutationFn: auth.requestRecovery, retry: false }); }
function useVerifyRecovery() { return useMutation({ mutationFn: auth.verifyRecovery, retry: false }); }
function useRequestRecoveryPhone() { return useMutation({ mutationFn: auth.requestRecoveryPhone, retry: false }); }
function useVerifyRecoveryPhone() { /* same as useVerifyLoginCode, with auth.verifyRecoveryPhone */ }
function useRequestStepUp() { return useMutation({ mutationFn: auth.requestStepUp, retry: false }); }

function useChangeEmailStart() { return useMutation({ mutationFn: auth.changeEmailStart, retry: false }); }
function useChangeEmailVerify() {
  const qc = useQueryClient();
  return useMutation({ mutationFn: auth.changeEmailVerify, onSuccess: () => qc.invalidateQueries({ queryKey: qk.me }) });
}
function useChangePhoneStart() { return useMutation({ mutationFn: auth.changePhoneStart, retry: false }); }
function useChangePhoneVerify() {
  const qc = useQueryClient();
  return useMutation({ mutationFn: auth.changePhoneVerify, onSuccess: () => qc.invalidateQueries({ queryKey: qk.me }) });
}

function useRevokeAllSessions() {
  const clear = useAuthStore((s) => s.clear);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.revokeAllSessions,
    onSuccess: () => { clear(); qc.clear(); }, // full logout — see Chapter 4 §4.10
  });
}

function useLogout() {
  const clear = useAuthStore((s) => s.clear);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: auth.logout,
    onSettled: () => { clear(); qc.clear(); }, // logout locally even if the network call fails
  });
}

// --- instagram ---
function useInstagramStatus() {
  return useQuery({
    queryKey: qk.instagramStatus,
    queryFn: instagram.getStatus,
    staleTime: 0,
    refetchInterval: (query) => (query.state.data?.connected ? false : 4000),
  });
}

function useInstagramAccounts() {
  return useQuery({ queryKey: qk.instagramAccounts, queryFn: instagram.listAccounts, staleTime: 30_000 });
}

function useConnectInstagram() {
  return useMutation({ mutationFn: instagram.connect, retry: false });
}

function useDisconnectInstagram() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (accountId: string) => instagram.disconnect(accountId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: qk.instagramStatus });
      qc.invalidateQueries({ queryKey: qk.instagramAccounts });
    },
  });
}

// --- automation ---
function useAutomations() {
  return useQuery({ queryKey: qk.automations, queryFn: automation.list, staleTime: 30_000 });
}

function useAutomation(id: string) {
  return useQuery({ queryKey: qk.automation(id), queryFn: () => automation.get(id), staleTime: 30_000 });
}

function useCreateAutomation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: automation.create,
    retry: false,
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.automations }),
  });
}

function useUpdateAutomation(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: AutomationUpdateInput) => automation.update(id, input),
    retry: false,
    onSuccess: (updated) => {
      qc.setQueryData(qk.automation(id), updated);
      qc.invalidateQueries({ queryKey: qk.automations });
    },
  });
}

function useDeleteAutomation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => automation.remove(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.automations }),
  });
}

// --- payment ---
function usePlans() {
  return useQuery({ queryKey: qk.plans, queryFn: payment.listPlans, staleTime: 5 * 60_000 });
}

function useSubscription() {
  return useQuery({
    queryKey: qk.subscription,
    queryFn: payment.getSubscription,
    // A 404 here means "no subscription yet" — not worth retrying; any other error gets one retry.
    retry: (failureCount, error) => (error as ApiError).status !== 404 && failureCount < 1,
  });
}

function useCreateCheckout() {
  return useMutation({
    mutationFn: (input: { planId: string; idempotencyKey: string }) => payment.createCheckout(input),
    retry: false,
  });
}

function useCancelSubscription() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (cancelAtPeriodEnd: boolean = true) => payment.cancelSubscription({ cancel_at_period_end: cancelAtPeriodEnd }),
    onSuccess: (updated) => qc.setQueryData(qk.subscription, updated),
  });
}

function useResumeSubscription() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: payment.resumeSubscription,
    onSuccess: (updated) => qc.setQueryData(qk.subscription, updated),
  });
}

function usePayments() {
  return useQuery({ queryKey: qk.payments, queryFn: payment.listPayments, staleTime: 30_000 });
}

function useInvoices() {
  return useQuery({ queryKey: qk.invoices, queryFn: payment.listInvoices, staleTime: 60_000 });
}

// --- instagram: profile refresh + media (new) ---
function useRefreshProfile(accountId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => instagram.refreshProfile(accountId),
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.instagramAccounts }),
  });
}

// The ONE genuinely paginated list in the product — offset-based, real pagination, unlike every
// other list query in this app (see Chapter 18 §18.13).
function useMediaList(accountId: string, { limit = 25, offset = 0 } = {}) {
  return useQuery({
    queryKey: qk.media(accountId, offset),
    queryFn: () => instagram.listMedia(accountId, { limit, offset }),
    staleTime: 30_000,
  });
}

function useSyncMedia(accountId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => instagram.syncMedia(accountId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["instagram", "media", accountId] }),
  });
}

// --- automation: message templates (new, not capability-gated) ---
function useMessageTemplates() {
  return useQuery({ queryKey: qk.templates, queryFn: automation.listTemplates, staleTime: 30_000 });
}

function useMessageTemplate(id: string) {
  return useQuery({ queryKey: qk.template(id), queryFn: () => automation.getTemplate(id), staleTime: 30_000 });
}

function useCreateMessageTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: automation.createTemplate,
    retry: false,
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.templates }),
  });
}

function useUpdateMessageTemplate(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: MessageTemplateUpdateInput) => automation.updateTemplate(id, input),
    retry: false,
    onSuccess: (updated) => {
      qc.setQueryData(qk.template(id), updated);
      qc.invalidateQueries({ queryKey: qk.templates });
    },
  });
}

function useDeleteMessageTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => automation.deleteTemplate(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.templates }),
  });
}
```

## 13.4 Invalidation map

| Mutation | Invalidates / updates |
|---|---|
| `useVerifyLoginCode`, `useVerifyRecoveryPhone`, `useRegisterComplete`, `useGoogleCallback` | `qk.me` |
| `useRefresh` (internal to `services/refresh.ts`, not a hook) | tokens only — **never** invalidate `qk.me` |
| `useLogout`, `useRevokeAllSessions` | clear `authStore` + `queryClient.clear()` (everything) |
| `useChangePhoneVerify` | also `qk.sessions` (replacing a number signs other devices out) |
| `useChangeEmailVerify`, `useChangePhoneVerify`, `useGoogleUnlink` | `qk.me` |
| `useConnectInstagram` → OAuth round trip → callback screen | `qk.instagramStatus`, `qk.instagramAccounts` |
| `useDisconnectInstagram` | `qk.instagramStatus`, `qk.instagramAccounts` |
| `useCreateAutomation`, `useDeleteAutomation` | `qk.automations` |
| `useUpdateAutomation(id)` | `setQueryData(qk.automation(id), ...)` + invalidate `qk.automations` |
| `useCreateCheckout` → Razorpay widget/hosted-page closes | invalidate `qk.subscription`, `qk.payments` (after the widget's own success callback, not the mutation's own response — see [Chapter 5](05-api-integration-guide.md#post-checkoutorder)) |
| `useCancelSubscription`, `useResumeSubscription` | `setQueryData(qk.subscription, ...)` |
| `useRefreshProfile` | `qk.instagramAccounts` |
| `useSyncMedia` | every `qk.media(accountId, *)` key for that account |
| `useCreateMessageTemplate`, `useDeleteMessageTemplate` | `qk.templates` |
| `useUpdateMessageTemplate(id)` | `setQueryData(qk.template(id), ...)` + invalidate `qk.templates` |

## 13.5 Refetch triggers

- **On screen focus**: `qk.sessions` (security-sensitive, always fresh).
- **On interval, conditionally**: `qk.instagramStatus` only while disconnected (§13.2).
- **On window/app refocus** (React Query default `refetchOnWindowFocus`): fine to leave enabled
  globally for everything except mutbasename data mid-form-edit — React Query already won't refetch
  over an active mutation.
- **Never poll** `qk.automations`, `qk.me`, `qk.instagramAccounts`, or `qk.loginHistory` — there is no
  backend push signal that would make continuous polling of these useful; rely on invalidation after
  the specific mutation that would change them.

## 13.6 Global QueryClient defaults

```ts
// providers/QueryProvider.tsx
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,     // sane default; override per-query per §13.2 where it matters
      retry: 1,
      refetchOnWindowFocus: true,
    },
    mutations: {
      retry: false,           // see §13.2 — never blind-retry a mutation in this API
    },
  },
});
```
