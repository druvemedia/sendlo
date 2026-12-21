# 14. Google Business Profile (GMB): mobile integration

> **New chapter (2026-10-03; route map re-verified 2026-10-04 at `ce3da4a`).** Verified against `gmb-service` and
> `infra/nginx/conf.d/sendlo.conf`. Audience: mobile (and web) client engineers.
>
> **The full field-level contract stays in [`GMB_FRONTEND_INTEGRATION.md`](../GMB_FRONTEND_INTEGRATION.md)**
> (request/response schemas, state machines, CTA rules, scheduling and series). This chapter does not
> duplicate it. It covers what that contract leaves implicit for a mobile client: the OAuth deep link,
> the endpoint map, and the synchronous-AI timeout behaviour.

## Endpoint map (52 creator routes, all Bearer JWT; the OAuth callback is browser-only)

Paths are under `/api/v1`. Section references (§) point into `GMB_FRONTEND_INTEGRATION.md`.

| Area | Routes | Contract |
|---|---|---|
| OAuth + accounts | `POST /gmb/oauth/connect` · `GET /gmb/oauth/callback` (browser only) · `GET /gmb/accounts` · `POST /gmb/accounts/{account_id}/disconnect` | §3, §6 |
| Locations | `GET /gmb/accounts/{account_id}/locations` · `POST /gmb/locations/{location_id}/enable` · `POST …/disable` | §4, §6 |
| Business context + logo | `GET/PUT /gmb/locations/{location_id}/context` · `POST/DELETE /gmb/locations/{location_id}/logo` (multipart, field `file`) · `GET /gmb/locations/{location_id}/logo` (owner-only preview, **raw `image/png`**, not the envelope) | §5, §6, §27.11 |
| Owner services | `GET /gmb/locations/{location_id}/services` · `POST /gmb/locations/{location_id}/owner-services` · `PATCH/DELETE /gmb/owner-services/{owner_service_id}` | §27.15 ("Owner service catalog (GMB-11G)") |
| Reply automation settings + consent | `GET/PUT /gmb/locations/{location_id}/automation` · `POST …/automation/consent` · `POST …/automation/consent/revoke` | §5, §6, §27.2 |
| Series-post auto-approval (GMB-12H-2) | `GET/PUT /gmb/locations/{location_id}/automation/posts` · `POST …/automation/posts/consent` · `POST …/automation/posts/consent/revoke` | §27.18 |
| Reviews | `GET /gmb/locations/{location_id}/reviews` (paginated) · `GET /gmb/reviews/{review_id}` · `POST /gmb/locations/{location_id}/sync` (queued) | §6, §27.1 |
| AI replies | `POST /gmb/reviews/{review_id}/reply` · `POST …/reply/regenerate` · `GET/PUT …/reply` · `POST …/reply/approve` · `POST …/reply/publish` | §7, §14 |
| AI Local Posts | `POST /gmb/locations/{location_id}/posts/generate` · `GET /gmb/locations/{location_id}/posts` (paginated) · `GET/PUT /gmb/posts/{post_id}` · `POST …/approve` · `POST …/publish` | §8–§13 |
| Edit / unpublish a live post (GMB-12H-1) | `POST /gmb/posts/{post_id}/google-update` · `DELETE /gmb/posts/{post_id}/google` | §27.17 |
| One-time scheduling | `POST/PUT/DELETE /gmb/posts/{post_id}/schedule` | §27.14 |
| Recurring series | `POST/GET /gmb/locations/{location_id}/post-series` · `GET/PUT/DELETE /gmb/post-series/{series_id}` · `POST …/pause` · `POST …/resume` · `GET …/occurrences` · `POST …/occurrences/{occurrence_id}/skip` | §27.15 |
| Analytics (Task 16) | `GET /gmb/analytics/{locations,performance,keywords,reviews,posts,automation,compare-locations,insights}` | [Chapter 16](16-business-analytics.md) |

Pagination for the four list endpoints (`page`, `page_size` default 20 / max 100, `metadata.total`) is in
[Chapter 5 §10](05-errors-realtime-pagination-uploads.md#10-pagination).

## OAuth on mobile

1. `POST /gmb/oauth/connect` with `{ "platform": "ios" }` or `{ "platform": "android" }` (default `"web"`).
   Response `data.authorization_url` is Google's consent URL. Rate limit 10/60 s.
2. Open it with `WebBrowser.openAuthSessionAsync(authorization_url, "sendlo://gmb/callback")`. Use the
   system auth session, not an embedded WebView (Google blocks OAuth in embedded WebViews).
3. Google redirects to `GET /api/v1/gmb/oauth/callback`, which the **backend** handles (code exchange,
   token storage). The app never sees an OAuth code.
4. The backend then redirects to the platform's configured URL: `GMB_CONNECT_IOS_REDIRECT_URL` /
   `GMB_CONNECT_ANDROID_REDIRECT_URL`, both defaulting to **`sendlo://gmb/callback`**, with
   `?gmb=connected|failed&reason=…`.
5. Treat the query string as a display hint only. Always follow up with `GET /gmb/accounts` (then
   `GET /gmb/accounts/{id}/locations`) and render the server's state. Do the same when the browser
   session is dismissed or returns `type: "cancel"`.

The `reason` values are in §3 of the contract. Deep-link registration and the router snippet are in
[handbook Chapter 15 §15.4](../frontend-handbook/15-mobile-integration.md#154-deep-links).

## Consent and owner services (quick reference)

- **4–5★ auto-reply needs explicit consent.** `PUT …/automation` can't switch on unattended replies.
  The owner must call `POST /gmb/locations/{id}/automation/consent` (and can withdraw with
  `…/consent/revoke`). `reply_mode` and the consent record come back on `GET …/automation`. Full rules:
  §27.2–§27.3.
- **Owner services** are Sendlo-only data (never written to Google). `GET …/services` returns the merged
  Google + owner list. `POST …/owner-services` accepts 1–50 items and returns
  `{created: [...], skipped: [{name, reason: "DUPLICATE"}]}`. Full rules: §27.15, paragraph "Owner service catalog (GMB-11G)".

## Synchronous AI generation and timeouts

Three GMB calls run AI generation **inside the HTTP request**:

| Call | Server-side AI budget (code default) | Retry semantics |
|---|---|---|
| `POST /gmb/reviews/{id}/reply` | 45 s chain (`GMB_REPLY_AI_CHAIN_TIMEOUT_SECONDS`), 15 s per provider | **Idempotent**: returns the existing reply if one exists. A per-review lock (≈85 s) makes a concurrent call return `409 "A reply is already being generated for this review"` |
| `POST /gmb/reviews/{id}/reply/regenerate` | same | **Not** idempotent: each successful call is a new attempt. Same lock → `409` while one is running |
| `POST /gmb/locations/{id}/posts/generate` | 45 s chain (`GMB_POST_AI_CHAIN_TIMEOUT_SECONDS`), outer wait 50 s | **Not** idempotent and **no lock**: every call that succeeds creates a **new draft post**. The post thumbnail is generated afterwards, asynchronously |

**Proxy timeout — not fixed.** In `infra/nginx/conf.d/sendlo.conf` (at `9ce9b53`), the `/api/v1/gmb`
location has **no** `proxy_read_timeout` override, so it uses the global **30 s** from
`infra/nginx/nginx.conf`. (Only `/api/v1/r` has 90 s and the WhatsApp stream has 3600 s.) A generation
that takes 30–50 s therefore produces a **`504 Gateway Timeout` from Nginx while gmb-service keeps
running and may still save the result**. The TLS front proxy in front of Nginx may have its own limit;
that wasn't verified.

A `504` (or any client-side timeout or dropped connection) on these calls means **the outcome is
unknown**, not "failed." Read the latest server state before you retry:

| After a 504 on… | Do this first | Then |
|---|---|---|
| `POST …/reply` | `GET /gmb/reviews/{id}/reply` (wait a few seconds; repeat while it reports in-progress or you get `409`) | If a draft exists, show it. Only call `POST …/reply` again if there is still none — it's safe, because it returns any existing reply |
| `POST …/reply/regenerate` | `GET /gmb/reviews/{id}/reply` and compare with the draft you had | Only regenerate again if the draft didn't change; otherwise you'd burn another attempt |
| `POST …/posts/generate` | `GET /gmb/locations/{id}/posts?page=1` and look for a draft created after you sent the request | If one is there, open it. **Do not resubmit blindly** — that creates a second draft |

Client rules:
- Set the client request timeout for these three calls to **at least 60 s**, so your HTTP client isn't
  the one cutting the request off first.
- Show progress ("Writing your reply… this can take up to a minute") and disable the button while it
  runs. Never auto-retry.
- `422` with an error item carrying `block_reason` (e.g. `TOPIC_UNRELATED`, `NO_TOPIC_AVAILABLE`) is a
  deliberate refusal, not a timeout. No post is created; render the reason (§5, "Manual topic relevance").
- Publishing calls (`…/reply/publish`, `…/posts/{id}/publish`) talk to Google, not the AI. Their own
  idempotency rules are in §13–§14.

## Other mobile notes

- **Logo upload** uses `multipart/form-data` with field `file` (see §27.11 for limits). The stored logo
  is private and no URL is returned. To show it, fetch `GET /gmb/locations/{id}/logo` with the Bearer
  token. It returns a raw PNG (errors still come back as JSON), so load it the same way as the Review
  Collector QR ([Chapter 13](13-review-collector.md#qr-code--get-reviewcampaignscampaign_idqrformatpngsvg)).
- **Review sync is queued**, not inline. `POST …/sync` returns once the sync is queued (or `409` if the
  location isn't eligible). Refresh the review list afterwards.
- **Reviewer photos and post thumbnails** come back as URLs in the review/post payloads. Post
  thumbnails are served publicly from `/gmb-post-images/thumbnails/…` with a short cache.
- There is no GMB realtime channel. Poll or refetch on screen focus.
