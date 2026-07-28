# 11. Loading States

## 11.1 Which pattern for which situation

| Situation | Pattern | Example |
|---|---|---|
| First load of a list/detail screen (`useQuery`, `isLoading`) | **Skeleton** matching the real content's shape | Automation list, sessions list, automation detail |
| A mutation in flight (`useMutation`, `isPending`) | **Button-loading** (spinner inside the button, button disabled) | Login, register steps, create/update/delete automation |
| A background refetch of already-cached data (`isFetching && !isLoading`) | **Subtle indicator only** (small inline spinner or none at all) — never blank the existing content | Automations list refetching after returning to the tab |
| Polling (`GET /instagram/status`) | No visible spinner after the first check — a quiet background poll with a static "waiting for Meta..." message | Instagram callback screen |
| Zero results, successfully loaded | **Empty state**, not a spinner and not a blank screen | "No automations yet" |
| A request that failed | **Retry state** — an inline error with a retry button, not a silent blank screen | Any `useQuery` with `isError` |
| No network connectivity | **Offline banner**, distinct from a generic error | See §11.6 |

## 11.2 Skeletons

Match the real layout's dimensions so there is no content-jump when data arrives:

```tsx
function AutomationListSkeleton() {
  return (
    <>
      {Array.from({ length: 4 }).map((_, i) => (
        <SkeletonRow key={i}>
          <SkeletonBlock width="60%" height={16} />
          <SkeletonBlock width="30%" height={12} style={{ marginTop: 8 }} />
        </SkeletonRow>
      ))}
    </>
  );
}

function AutomationListScreen() {
  const { data, isLoading, isError, refetch } = useAutomations();
  if (isLoading) return <AutomationListSkeleton />;
  if (isError) return <RetryState onRetry={refetch} />;
  if (data!.length === 0) return <EmptyState title="No automations yet" cta="Create your first automation" />;
  return <AutomationList items={data!} />;
}
```

Screens that need a skeleton, per [Chapter 6](06-screen-flows.md): Automation List, Automation Detail,
Sessions, Login History, Instagram Accounts.

## 11.3 Spinners

Use a full-screen spinner **only** on Splash (§6.2) while resolving the initial silent refresh — every
other loading state should be scoped to the specific region of UI it affects (a button, a card, a
list), never the whole screen, so navigation/back buttons/tab bars stay usable.

## 11.4 Button loading

```tsx
function LoginButton() {
  const login = useLogin();
  return (
    <Button disabled={login.isPending} onPress={() => login.mutate(formValues)}>
      {login.isPending ? <Spinner size="small" /> : "Log In"}
    </Button>
  );
}
```

Every mutation hook from [Chapter 5](05-api-integration-guide.md) should drive its trigger button this
way — disable the button and show its spinner for the mutation's `isPending` duration. Never allow a
double-submit (especially important for `POST /oauth/connect`, which opens a redirect — a
double-tap opens two competing OAuth flows).

## 11.5 Empty states

| Screen | Empty condition | Copy |
|---|---|---|
| Automation List | `GET /automation` → `[]` | "No automations yet — create your first one to start auto-replying to comments." + CTA |
| Instagram Accounts | `GET /accounts` → `[]` | "No Instagram accounts connected yet." + CTA |
| Sessions | practically unreachable (caller always has ≥1 session) | not needed |
| Login History | practically unreachable after first login | not needed |

Never render a bare empty `<div>` or an unstyled "No data" — always pair with a clear next action.

## 11.6 Retry, offline, and slow network

```tsx
function RetryState({ onRetry, message = "Something went wrong." }: { onRetry: () => void; message?: string }) {
  return (
    <View>
      <Text>{message}</Text>
      <Button onPress={onRetry}>Try again</Button>
    </View>
  );
}
```

- **Offline detection**: use `navigator.onLine` + an `online`/`offline` listener (web), `NetInfo` (Expo)
  to show a persistent top banner ("You're offline — some actions are unavailable") rather than letting
  every in-flight query fail individually with a generic error.
- **Slow network**: React Query's `isFetching` (distinct from `isLoading`) lets you show a subtle
  "syncing..." indicator without blanking existing content — use this for background refetches
  triggered by `refetchInterval` (Instagram status polling) or window/tab refocus.
- **This backend has no `Retry-After` header** on `429`/`5xx` — don't attempt to read one. Size your
  backoff from the documented window sizes in [Chapter 5](05-api-integration-guide.md) /
  [Chapter 10](10-error-handling.md) instead.
- **Never auto-retry a mutation with real side effects** (OTP request, login, automation create) on a
  network failure — surface the failure and let the user explicitly resubmit, since blind auto-retry
  risks a duplicate side effect (e.g. two OTPs sent, hitting the resend cooldown on the second one).
