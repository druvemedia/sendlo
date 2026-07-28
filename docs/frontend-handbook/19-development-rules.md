# 19. Development Rules

Coding standards specific to building against this backend — not a generic style guide. Pair with
whatever your team's linter/formatter already enforces; these rules are about **contract fidelity and
architectural boundaries**, not whitespace.

## 19.1 Folder & file naming

- `api/`, `hooks/`, `store/`, `types/`, `services/` — exactly the layer names from
  [Chapter 2](02-frontend-architecture.md#22-recommended-folder-structure). Don't introduce a
  differently-named parallel layer (`network/`, `queries/`) for the same responsibility.
- One file per backend **service** in `api/` (`auth.ts`, `instagram.ts`, `automation.ts`) — never one
  file per endpoint, and never one giant `api.ts` mixing all three services' calls.
- One hook file per backend **action** in `hooks/` (`useLogin.ts`, `useCreateAutomation.ts`) — a hook
  file's name should be guessable from the endpoint it wraps.
- Types live in `types/<domain>.ts` matching the `api/<domain>.ts` split (`auth.ts`, `instagram.ts`,
  `automation.ts`, plus the shared `envelope.ts`).

## 19.2 Hooks

- Every backend call from a component goes through a named hook — **never** call `api/*.ts` functions
  directly inside a component body (see [Chapter 2 §2.2](02-frontend-architecture.md#22-recommended-folder-structure)).
- A mutation hook owns its own cache-invalidation side effects (`onSuccess`) — a component should never
  need to manually call `queryClient.invalidateQueries` after calling a mutation hook's `.mutate()`.
- Query hooks always specify their `staleTime`/`retry` explicitly per
  [Chapter 13 §13.2](13-react-query-guide.md#132-per-query-cachestaleretry-policy) — never rely on an
  implicit global default for anything security-sensitive (`qk.sessions`) or polling-based
  (`qk.instagramStatus`).

## 19.3 API layer

- `api/*.ts` functions are **pure** — no React, no Zustand, no side effects beyond the network call
  itself (see [Chapter 8 §8.8](08-api-layer.md#88-best-practices-for-this-layer)).
- Field names in request/response TypeScript types match the backend's wire format **exactly**
  (`snake_case`, matching [Chapter 9](09-typescript-models.md)) — do not camelCase-transform at this
  layer; if you want camelCase in component-facing code, do that transform in the hook layer, once, in
  one place.
- Never construct a URL path with string concatenation of unsanitized user input beyond a UUID path
  param (`automation/{id}`) — there is no query-string-built list filter/search to worry about (see
  [Chapter 18 §18.12](18-not-implemented.md#1812-search)), but always URL-encode query params on the
  one endpoint that does take them (`GET /oauth/callback`).

## 19.4 Components

- Components render state from hooks; they do not fetch, do not know query keys, do not know HTTP
  status codes. A component receives `isLoading`/`isError`/`data`/mutation `isPending` and renders
  accordingly per [Chapter 11](11-loading-states.md).
- Every screen that renders a list or detail from a `useQuery` must handle all four states: loading
  (skeleton), error (retry), empty (empty state), and success — no screen ships with only the
  happy-path branch implemented.
- Every screen that triggers a mutation must disable its trigger while `isPending` and surface the
  mapped error message on failure (see [Chapter 10](10-error-handling.md)) — no screen ships with a
  button that can be double-tapped or that silently swallows a failure.

## 19.5 Types

- Never use `any` for a request/response shape — every endpoint's shape is fully specified in
  [Chapter 9](09-typescript-models.md); if you think you need `any`, you've likely found a gap this
  handbook should be updated to cover (or a feature from
  [Chapter 18](18-not-implemented.md) that doesn't have a real contract yet — in which case, don't
  build the integration at all).
- Nullable fields (`phone: string | null`, `link: string | null`, etc.) must be typed as nullable, not
  optional (`?`) — the backend always includes these keys in the response, just sometimes with a `null`
  value; conflating "absent" and "null" will cause subtle bugs in form-diffing logic (see
  [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)'s `null`-vs-omitted distinction
  on `PATCH /automation`).

## 19.6 React Query

- Query keys only ever come from the single `qk` object in
  [Chapter 13 §13.1](13-react-query-guide.md#131-query-keys) — never an inline array literal at a call
  site, or an invalidation elsewhere in the app will silently miss it.
- Mutations default to `retry: false` app-wide (see
  [Chapter 13 §13.6](13-react-query-guide.md#136-global-queryclient-defaults)) — do not override this
  per-mutation without a specific, documented reason.
- Optimistic updates are reserved for the one case documented in
  [Chapter 7 §7.9](07-state-management.md#79-optimistic-updates--where-theyre-worth-it-where-they-arent)
  (toggling `Automation.enabled`) unless a new case is deliberately designed with the same
  rollback-on-error rigor.

## 19.7 Error handling

- Every `ApiError` is mapped through the single `getDisplayMessage()` utility
  ([Chapter 10 §10.3](10-error-handling.md#103-a-single-error-mapping-utility)) — never inline a raw
  `error.message` string in a component.
- Every capability-gate `403` is routed through the single `handleCapabilityError` mapping
  ([Chapter 10 §10.2](10-error-handling.md#403-forbidden-capability-gate)) — never hardcode a
  screen-specific `if (error.code === "...")` branch that duplicates this logic.

## 19.8 Performance

- `qk.instagramStatus` polling (§13.2) must be conditionally disabled (`connected === true` stops it) —
  never leave an unconditional interval poll running in the background once its purpose (waiting on an
  OAuth round-trip) is satisfied.
- Prefetch only the two cases identified in your integration reference (Instagram accounts before
  opening the automation-create form; an automation's detail on row hover/focus) — do not blanket
  prefetch every list's every detail page speculatively.
- Because every list endpoint is unpaginated (§18.13), a very large automation/session list will render
  its entire result set at once — if a given account's list grows large enough to cause jank, virtualize
  the list client-side (e.g. `FlashList`/`react-window`) rather than attempting to invent client-side
  pagination against a backend that doesn't support it.

## 19.9 Accessibility

- The OTP input, password strength checklist, and capability-gate onboarding flow are on the **critical
  path for every single user** — these three components in particular must be fully keyboard-navigable
  and screen-reader-labeled; treat their accessibility bugs as high-priority, not polish.
- Every icon-only button (revoke session, disconnect account, delete automation) needs an accessible
  label distinct from its visual icon.
- Every toast/banner driven by [Chapter 10](10-error-handling.md)'s error mapping must also be
  announced to assistive technology (e.g. `aria-live="polite"` on web, `AccessibilityInfo.announceForAccessibility`
  on Expo) — a silent visual-only toast is not sufficient for a form submission failure.
