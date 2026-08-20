# 17. Reusable Components

A shared `components/ui/` library every screen in [Chapter 6](06-screen-flows.md) draws from. Listed
with the specific Sendlo behaviors each one must support (not a generic design-system spec).

## 17.1 Buttons

- **`PrimaryButton`** — supports a `loading` prop (spinner replaces label, button stays same width,
  `disabled` while loading) — see [Chapter 11 §11.4](11-loading-states.md#114-button-loading). Used for
  every mutation trigger in [Chapter 5](05-api-integration-guide.md).
- **`DestructiveButton`** — red/danger variant, always paired with a confirm dialog (automation delete,
  Instagram disconnect, revoke-all-sessions).
- **`LinkButton`** — text-only, for secondary actions ("Forgot password?", "Resend code").

## 17.2 Inputs

- **`TextField`** — label, inline error slot (wired to `errors[].field` per
  [Chapter 10 §10.3](10-error-handling.md#103-a-single-error-mapping-utility)), disabled-while-submitting state.
- **`PasswordField`** — show/hide toggle, plus the live 3-rule checklist from
  [Chapter 12 §12.4](12-forms.md#124-password).
- **`PhoneField`** — country-code-aware input (see [Chapter 12 §12.2](12-forms.md#122-phone) for why
  this matters given the backend's India-biased default region assumption).
- **`OTP Input`** — 6 segmented boxes, auto-advance, auto-submit on completion, paste support (a user
  pasting a 6-digit code from SMS/email should fill all boxes at once). See
  [Chapter 12 §12.3](12-forms.md#123-otp).

## 17.3 Modal / Dialogs

- **`ConfirmDialog`** — used before every destructive action: automation delete, Instagram disconnect,
  revoke-all-sessions, Google unlink. Always states the specific consequence in its body copy (e.g.
  "This automation will stop sending DMs immediately"), never a generic "Are you sure?".
- **`Sheet`/`Modal`** — for the automation create/edit form on mobile (a full-screen sheet), vs. a
  route-based page on web (see [Chapter 16](16-web-integration.md)).

## 17.4 Skeletons

- **`SkeletonRow`**, **`SkeletonBlock`** — primitive shapes composed into per-screen skeleton layouts
  (see [Chapter 11 §11.2](11-loading-states.md#112-skeletons)). One skeleton component per list type
  (automation row, session row) rather than one generic "loading card" — match real dimensions.

## 17.5 Cards / Lists

- **`AutomationCard`** — keyword, match type badge, enabled/disabled toggle (optimistic — see
  [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)), priority indicator.
- **`SessionCard`** — device name/browser/OS, "this device" badge (`is_current`), last-seen timestamp,
  revoke button (disabled on the current-device row — there is no per-session revoke endpoint, only
  revoke-all, so this card's revoke button should be visually distinct from — and clearly explain its
  relationship to — the single global "log out everywhere" action).
- **`InstagramAccountCard`** — username, account type badge, connected/disconnected state, disconnect
  action.

## 17.6 Empty States

- **`EmptyState`** — icon/illustration slot, title, description, optional CTA button. Used for zero
  automations, zero Instagram accounts (see [Chapter 11 §11.5](11-loading-states.md#115-empty-states)).

## 17.7 Error States

- **`RetryState`** — inline error message + retry button, used for any failed `useQuery` (see
  [Chapter 11 §11.6](11-loading-states.md#116-retry-offline-and-slow-network)).
- **`InlineFieldError`** — small red text under a form field, driven by
  [Chapter 10](10-error-handling.md)'s error-mapping utility.
- **`Toast`/`Banner`** — success/error/info variants; success toasts per
  [Chapter 5](05-api-integration-guide.md)'s per-endpoint "Toast" recommendations, error banners driven
  by `getDisplayMessage()` from [Chapter 10 §10.3](10-error-handling.md#103-a-single-error-mapping-utility).
- **`OfflineBanner`** — persistent top banner shown while `navigator.onLine`/`NetInfo` reports
  disconnected (see [Chapter 15 §15.6](15-mobile-integration.md#156-offline-behavior)).

## 17.8 Capability / Onboarding components

- **`OnboardingChecklistCard`** — a Dashboard widget showing the 4–5 capability requirements from
  [Chapter 4 §4.11](04-authentication-guide.md#capability-gates) as a checklist with per-item CTA links,
  so a partially-onboarded user always has a visible path forward without waiting to hit a `403`.
- **`CapabilityGate`** — the navigation-guard component itself (see
  [Chapter 14 §14.2](14-navigation-guide.md#142-the-capability-gate-as-a-navigation-guard)) — not a
  visual component, but belongs in this shared layer since every gated screen wraps in it.

## 17.9 Placeholder components for not-yet-implemented features

Per [Chapter 18](18-not-implemented.md)'s "never remove UI" rule: build a **`ComingSoonCard`** /
**`DisabledFeatureRow`** primitive now, so product can wire up Chat/Media-upload-beyond-avatar/AI/
Workspace/Admin placeholders (§18) consistently, without every team inventing its own disabled-state
styling later. **Billing, Analytics, and Notifications are no longer in this list** — all three are real,
implemented services; build their actual screens per
[Chapter 5](05-api-integration-guide.md#payment-service) /
[Chapter 6 §6.17](06-screen-flows.md#617-billing--plans-checkout-subscription-payment--invoice-history)
for billing, [Chapter 5](05-api-integration-guide.md#analytics-service) /
[Chapter 6 §6.20](06-screen-flows.md#620-analytics-dashboard-analytics-service--new) for analytics, and
[the notification-service reference](../frontend-integration/11-notification-service.md) for
notifications — never a `ComingSoonCard` for any of the three.
```tsx
function ComingSoonCard({ title, description }: { title: string; description: string }) {
  return (
    <Card disabled>
      <Text style={styles.title}>{title}</Text>
      <Text style={styles.description}>{description}</Text>
      <Badge>Coming soon</Badge>
    </Card>
  );
}
```
