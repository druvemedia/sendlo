# 14. Navigation Guide

> **Updated 2026-12-15:** people sign in with a code sent to their mobile number; passwords are gone. Contract:
> [Authentication](../frontend-integration/01-authentication.md).

## 14.1 Route classes

| Class | Screens | Guard condition |
|---|---|---|
| **Public** | Onboarding/marketing, Login + code, Register + code steps, Recover, Instagram OAuth callback | None — must render even with no valid session (the OAuth callback in particular may be opened in a browser context with no app session at all) |
| **Guest-only** | Login, Register | Redirect **away** to Dashboard if already authenticated — don't show a login form to a logged-in user who deep-links back to `/login` |
| **Protected** | Dashboard, Profile, Settings, Sessions, Login History, **Billing/Plans/Checkout/Subscription/Payments/Invoices**, **Analytics Dashboard** | Redirect to Login if `authStore.status !== "authenticated"` (after attempting one silent refresh — see [Chapter 4 §4.8](04-authentication-guide.md#48-session-expiry--silent-refresh)) |
| **Capability-gated** | Automation List/Create/Detail/Edit | Protected, **plus** the derived onboarding-step check from [Chapter 7 §7.4](07-state-management.md#74-onboarding--capability-state--derived-never-fetched-or-stored-directly) — **billing routes are NOT capability-gated**; a user can view plans/manage a subscription regardless of email/phone/Instagram state, since payment-service checks none of those |

There is **no role-based route class** — see [Chapter 1 §1.3](01-project-overview.md#13-authentication-model):
exactly one account type exists in this backend. Do not build an admin/staff navigation branch.

## 14.2 The capability gate as a navigation guard

```mermaid
flowchart TD
    A["Protected route requested"] --> B{"authenticated?"}
    B -- no --> Login
    B -- yes --> C{"route is capability-gated?"}
    C -- no --> Render["Render the screen"]
    C -- yes --> D["useOnboardingStep()"]
    D -- "loading" --> Spinner
    D -- "verify_email" --> VerifyEmail
    D -- "verify_phone" --> VerifyPhone
    D -- "connect_instagram" --> ConnectInstagram
    D -- "reconnect_instagram" --> ReconnectInstagram
    D -- "complete" --> Render
```

Implement this as a single wrapper component/HOC (`<CapabilityGate>`), not copy-pasted per screen:

```tsx
function CapabilityGate({ children }: { children: React.ReactNode }) {
  const step = useOnboardingStep();
  const navigate = useNavigate(); // or Expo Router's router

  useEffect(() => {
    if (step === "loading" || step === "complete") return;
    const routeByStep: Record<string, string> = {
      verify_email: "/verify-email",
      verify_phone: "/verify-phone",
      connect_instagram: "/instagram/connect",
      reconnect_instagram: "/instagram/connect",
    };
    navigate(routeByStep[step]);
  }, [step]);

  if (step !== "complete") return <FullScreenSpinner />;
  return <>{children}</>;
}
```

Also keep the **reactive** fallback from [Chapter 10 §10.2](10-error-handling.md#403-forbidden-capability-gate)
(`handleCapabilityError`) on every automation mutation call site — state can change between this proactive
check and a later mutating call (e.g. the Instagram token expiring mid-session).

## 14.3 Deep linking

| Deep link target | Handling |
|---|---|
| Instagram OAuth callback (`sendlo://instagram/callback?code=...&state=...` on mobile, or an HTTPS
  path on web) | Must resolve **without** requiring an active app session in that browser/webview context — see [Chapter 6 §6.8](06-screen-flows.md#68-connect-instagram--instagram-oauth-callback) |
| Google OAuth callback | Same — public route, no auth guard |
| A specific automation (`sendlo://automation/{id}`) | Capability-gated **and** protected — if the deep link is opened pre-auth, stash the target id, run the normal login/capability flow, then navigate to it once `step === "complete"` |
| Billing checkout callback (`sendlo://billing/checkout-callback`) | Return target for Razorpay's hosted subscription-mandate page (`short_url`) — protected but **not** capability-gated (see §14.1); on arrival, poll `GET /subscription` per [Chapter 6 §6.17](06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history) |

There is no other deep-linkable resource in the product today (no shareable public profile/campaign
page — see [Chapter 18](18-not-implemented.md)).

## 14.4 Expo Navigation (React Navigation / Expo Router)

```
app/
  (public)/
    onboarding.tsx
    login.tsx
    register.tsx
    login-code.tsx
    register-otp.tsx
    recover.tsx
    instagram-callback.tsx     # deep-link target, no auth guard
  (protected)/
    _layout.tsx                 # wraps children in the auth guard
    dashboard.tsx
    profile.tsx
    settings.tsx
    sessions.tsx
    login-history.tsx
    (gated)/
      _layout.tsx                # wraps children in <CapabilityGate>
      automation/
        index.tsx
        create.tsx
        [id].tsx
    billing/                      # protected, NOT capability-gated — see route class table above
      plans.tsx
      subscription.tsx
      payments.tsx
      invoices.tsx
      checkout-callback.tsx       # deep-link target for the Razorpay subscription hosted-page (short_url) redirect
    analytics.tsx                 # protected, NOT capability-gated — see §6.20
```

> The subscription checkout path (`short_url`) is a **full navigation away** to Razorpay's own hosted
> page, same shape as the Instagram OAuth flow — it needs a deep-link return target
> (`sendlo://billing/checkout-callback`) registered the same way as
> [§14.3](#143-deep-linking)'s Instagram entry. The one-time order path (Razorpay Checkout.js /
> `react-native-razorpay`) does **not** need a deep link — it's an in-app modal/native SDK, not a
> browser redirect.

`app.json` must register the custom scheme used for the Instagram/Google callback deep links:
```json
{ "expo": { "scheme": "sendlo" } }
```
See [Chapter 15](15-mobile-integration.md#deep-links) for the full Expo deep-link wiring.

## 14.5 Next.js Navigation (App Router)

```
app/
  (public)/
    login/page.tsx
    register/page.tsx
    register/otp/page.tsx
    recover/page.tsx
    instagram/callback/page.tsx   # matches NEXT_PUBLIC_INSTAGRAM_OAUTH_CALLBACK_PATH — no auth guard
    auth/google/callback/page.tsx
  (protected)/
    layout.tsx                    # server/client guard — see Chapter 16
    dashboard/page.tsx
    profile/page.tsx
    settings/page.tsx
    sessions/page.tsx
    (gated)/
      layout.tsx                  # wraps children in <CapabilityGate>
      automation/page.tsx
      automation/create/page.tsx
      automation/[id]/page.tsx
    billing/                       # protected, NOT capability-gated
      plans/page.tsx
      subscription/page.tsx
      payments/page.tsx
      invoices/page.tsx
      checkout-callback/page.tsx   # return target for Razorpay's hosted subscription-mandate page
middleware.ts                     # lightweight redirect-if-no-token check — see Chapter 16
```

Full middleware/SSR-vs-CSR guidance is in [Chapter 16](16-web-integration.md).

## 14.6 What "Role Handling" means here (spoiler: it doesn't apply)

The original brief for a generic SaaS asks for role-based route handling (admin vs. user, etc.).
**Not implemented in backend** — see [Chapter 1 §1.3](01-project-overview.md#13-authentication-model)
and [Chapter 18](18-not-implemented.md#adminrole-system). Do not build a role-switch in navigation;
every authenticated user sees the same navigation tree, gated only by the capability checks in §14.2.
