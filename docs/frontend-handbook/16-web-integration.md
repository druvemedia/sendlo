# 16. Web Integration (Next.js)

## 16.1 Token storage on web

Because this backend is **bearer-token-only** (no cookie-based sessions — see
[Chapter 1 §1.3](01-project-overview.md#13-authentication-model)), there is no server-set httpOnly
cookie to lean on. Two reasonable strategies:

**Option A — client-held tokens (simplest, works with the exact same `api/`/`services/` layer as
mobile)**: keep the access token in memory (a module-level variable or `authStore`) and the refresh
token in `localStorage` or an app-set (not backend-set) httpOnly-if-possible cookie. Accept the XSS
exposure tradeoff that comes with any client-readable token storage — mitigate via strict CSP and
never `dangerouslySetInnerHTML`-ing untrusted content anywhere in the app.

**Option B — a thin Next.js API route as a token vault**: your Next.js server holds the refresh token in
a `httpOnly, Secure, SameSite=Strict` cookie it sets itself (not from Sendlo's backend, which doesn't
set cookies), and a Next.js Route Handler proxies `/api/auth/refresh` server-side, returning only a
short-lived access token to client JS. This is meaningfully more secure against XSS but adds a proxy
layer your mobile app doesn't have — the `api/` layer's *contract* stays the same, but its
*implementation* diverges between platforms at this one point.

This handbook does not mandate one over the other — pick based on your team's security posture, but
**document the choice**, since it changes where `services/refresh.ts` (Chapter 8) actually runs (client
bundle vs. a Next.js server route).

## 16.2 Middleware

A lightweight `middleware.ts` can short-circuit obviously-unauthenticated requests to protected routes
before any React code runs — but it can only check for token *presence*, not validity (middleware runs
at the edge, without your JWT secret, and shouldn't have it):

```ts
// middleware.ts
import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

const PUBLIC_PATHS = ["/login", "/register", "/forgot-password", "/reset-password", "/instagram/callback", "/auth/google/callback"];

export function middleware(request: NextRequest) {
  const hasRefreshToken = request.cookies.has("sendlo_refresh_present"); // a non-httpOnly marker cookie, NOT the token itself
  const isPublic = PUBLIC_PATHS.some((p) => request.nextUrl.pathname.startsWith(p));

  if (!hasRefreshToken && !isPublic) {
    return NextResponse.redirect(new URL("/login", request.url));
  }
  return NextResponse.next();
}
```

The **real** authentication check (is the token actually valid, has the capability gate been satisfied)
still happens client-side via `AuthProvider` + `<CapabilityGate>` (Chapter 14) — middleware here is a
UX optimization (skip rendering a protected page's shell before redirecting), not a security boundary.
Never put the actual JWT secret or verification logic in Next.js middleware; **only auth-service can
authoritatively verify a token** — every other check anywhere is a client-side convenience.

## 16.3 SSR vs. CSR

Because every meaningful resource in Sendlo (`GET /me`, automations, Instagram status) requires a
per-user Bearer token, there is limited value in Server Components/SSR fetching them directly unless
you've adopted Option B from §16.1 (server-held tokens). For most teams:

- **Render the app shell (nav, layout) via Server Components** — no backend call needed for static
  chrome.
- **Fetch all Sendlo data client-side** via the React Query hooks from [Chapter 13](13-react-query-guide.md),
  inside Client Components (`"use client"`).
- If you do adopt server-side data fetching (Option B), use React Query's
  `dehydrate`/`HydrationBoundary` pattern to prefetch on the server and hand off to the client cache
  seamlessly — but this only pays off for genuinely public, unauthenticated data, of which this product
  currently has **none** (every endpoint except the OAuth callbacks requires either no auth at all as a
  pure pass-through, or a user-specific Bearer token).

## 16.4 Route protection (App Router)

```tsx
// app/(protected)/layout.tsx
"use client";
export default function ProtectedLayout({ children }: { children: React.ReactNode }) {
  const status = useAuthStore((s) => s.status);
  const router = useRouter();

  useEffect(() => {
    if (status === "unauthenticated") router.replace("/login");
  }, [status]);

  if (status !== "authenticated") return <FullScreenSpinner />;
  return <>{children}</>;
}
```

```tsx
// app/(protected)/(gated)/layout.tsx
"use client";
export default function GatedLayout({ children }: { children: React.ReactNode }) {
  return <CapabilityGate>{children}</CapabilityGate>; // from Chapter 14 §14.2
}
```

## 16.5 The Instagram/Google OAuth callback pages

> **Updated**: the Instagram callback page no longer calls the backend at all. `GET /oauth/callback`
> is Meta's redirect target, hit directly by the backend — it completes the whole OAuth exchange
> server-side and 302s the browser to this page with a bare `?instagram=connected|failed&reason=...`
> status. This page just reads that status off its own URL and refetches real state via
> `GET /instagram/status` — it never sees an OAuth `code`. (Google's callback page is unchanged — it
> still receives `code`/`state` directly, since that flow intentionally keeps the exchange
> client-initiated; see [Chapter 4 §4.4](04-authentication-guide.md#44-google-sign-in).)

Both are **public** routes (no auth guard):

```tsx
// app/instagram/callback/page.tsx
"use client";
export default function InstagramCallbackPage() {
  const searchParams = useSearchParams();
  const qc = useQueryClient();
  const router = useRouter();
  const [result, setResult] = useState<"loading" | "success" | "failed">("loading");
  const reason = searchParams.get("reason"); // only set when result === "failed"

  useEffect(() => {
    const status = searchParams.get("instagram");
    if (status === "connected") {
      qc.invalidateQueries({ queryKey: qk.instagramStatus });
      qc.invalidateQueries({ queryKey: qk.instagramAccounts });
      setResult("success");
      setTimeout(() => router.replace("/dashboard"), 1200);
    } else {
      setResult("failed"); // branch further UI copy on `reason` — see Chapter 5's outcome table
    }
  }, []);

  // render per `result`/`reason` — see Chapter 6 §6.8 for the full state list
}
```

## 16.6 CORS reminder

Every backend service must have your Next.js app's actual origin (including every preview-deployment
subdomain, if you deploy previews) in its `CORS_ORIGINS` config — see
[Chapter 3 §3.5](03-environment-setup.md#35-cors-note-web-only). This is the most common
"works locally, broken in staging" issue for a new web frontend.
