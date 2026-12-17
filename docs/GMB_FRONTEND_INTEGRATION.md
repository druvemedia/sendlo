# GMB FRONTEND INTEGRATION CONTRACT

## 1. Document purpose

This document is the **single authoritative contract** for building a frontend against `gmb-service` (Google Business Profile / "GMB" review-reply and Local Post automation). It is written for frontend engineers who must implement OAuth connection, location management, review reply workflow, and Local Post workflow **without reading gmb-service's Python source**.

- **Intended consumers**: web/mobile frontend engineers integrating the Sendlo dashboard's GMB module; QA writing integration tests against this API.
- **Backend audited**: `gmb-service` at commit `7b811c82955c87448f99c353b9f9b37fc78fee65` ("gmb - structured local post cta").
- **Scope**: every currently-implemented `/gmb/*` HTTP endpoint, its exact request/response shape, its state machines, its error behavior, and its rate limits — as they exist in code today, not as originally planned.
- **This is an integration contract, not a design document.** Where this document and an older planning doc (e.g. `docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md`) disagree, **this document and the current code are authoritative**; any conflict found during the audit is called out explicitly in §23.

> **GMB backend HEAD: `7b811c82955c87448f99c353b9f9b37fc78fee65`** — sections 1-26 below reflect this commit and are otherwise UNCHANGED and still accurate for everything they describe (OAuth, accounts, locations, business context, the legacy automation kill switch, the core review/reply/publish endpoints, Local Posts). The backend has since shipped GMB-9A through GMB-9F — additive only, nothing in sections 1-26 was removed or changed — see **§27** for exactly what's new and how the frontend (GMB-9G) integrates it. The "feature-frozen" line above no longer holds; §27 is the current freeze point.

Locked backend phases this contract reflects: GMB-1 (OAuth + onboarding) → GMB-2 (profile sync + retention) → GMB-3 (review sync) → GMB-4 (AI review reply workflow) → GMB-5 (review reply publishing) → GMB-6 (Local Post approval + publishing) → GMB-7 (Local Post content retention sweep) → GMB-8 (structured Local Post CTA). §27 adds GMB-9A (review media/reviewer photo) → GMB-9C (reply provenance/owner-replace) → GMB-9D (explicit automation consent) → GMB-9F (the automation worker) → GMB-9G (this frontend integration) → GMB-9H (backend-only: closes 3 of §27.2/§27's own previously-documented contract gaps — see §27.6; the frontend has not yet integrated these fields).

> **2026-09-21 — GMB-I3, approve() state enforcement is now server-side for both resource types.** `POST .../posts/{id}/approve` (commit `b540f1190d13f3ca9482f9c4c994ea9cbdba7310`, "gmb - enforce post approve state") and `POST .../reviews/{id}/reply/approve` (commit `cbf75bb8ba7a915578df326416f5d78f745c18e9`, "gmb - enforce reply approve state") now each independently reject an approve call from any non-draft state with `409 CONFLICT`, regardless of what the frontend does — see §7/§8/§12 for the exact per-state contract and messages. This closes a previously-real gap where the backend accepted `approve()` from any state and relied entirely on the frontend hiding the button.

---

## 2. Backend / frontend architecture

**Base URL.** Every gmb-service route is served under one Nginx prefix, `/api/v1/gmb/*` (see `infra/nginx/conf.d/sendlo.conf`), proxied to the `gmb-service` container. A frontend should call:

```
https://<api-host>/api/v1/gmb/...
```

Every path in this document is written **without** the `/api/v1` prefix (e.g. `/gmb/accounts`) to match how the FastAPI routers themselves declare paths — prepend `/api/v1` for the real URL. `GET /gmb/oauth/callback` is the one route that must be publicly reachable (Google redirects a real browser to it directly) — it is not called via `fetch`/`axios` from frontend JS.

**Authentication mechanism.** Bearer JWT in the `Authorization` header, issued by `auth-service` and verified locally by every other service (including gmb-service) via a shared HMAC secret:

```
Authorization: Bearer <access_token>
```

- No cookies are used for GMB API auth. There is no session cookie fallback.
- The JWT must be an **access** token (not a refresh token) — `type` claim must be `"access"`.
- The token's `sub` claim is the Sendlo `user_id` (UUID) — this is the ownership key for every GMB resource (accounts, locations, reviews, replies, posts).
- Tokens carry `iss`/`aud` claims (`"sendlo"` / `"sendlo-api"` by default) that gmb-service validates; a token without these fails verification the same way an expired one does.
- `GET /gmb/oauth/callback` is the **only** unauthenticated GMB endpoint — Google's browser redirect cannot carry an `Authorization` header, so identity is instead tied back to the user via the opaque `state` parameter minted by `POST /gmb/oauth/connect`.

**Required headers for every authenticated call:**
```
Authorization: Bearer <access_token>
Content-Type: application/json   (for any request with a JSON body)
```

**Response envelope.** Every endpoint (success or error) returns the same JSON shape:

```jsonc
{
  "success": true,
  "message": "Success",
  "data": { /* endpoint-specific payload, or null */ },
  "errors": [],
  "metadata": null   // or { "request_id", "page", "page_size", "total" }
}
```

- `success` — `false` on any error response (4xx/5xx from this service).
- `data` — the payload described per-endpoint below. `null` on error, and `null` on a few specific success cases described inline (e.g. `GET /gmb/locations/{id}/context` with no context saved yet).
- `errors` — a list of `{ "code"/"field", "message", ... }` objects (see §6 "Error response shape" and §16). Empty list on success.
- `metadata` — `null` unless the endpoint paginates (`page`/`page_size`/`total`) or the framework attached a `request_id`.

**Pagination convention.** List endpoints (`GET /gmb/locations/{id}/reviews`, `GET /gmb/locations/{id}/posts`) use 1-based page/page_size query params and return `metadata.total`:

```
GET /gmb/locations/{id}/reviews?page=1&page_size=20
```
- `page`: integer, default `1`, minimum `1` (values `< 1` → `422`).
- `page_size`: integer, default `20`, minimum `1`, **maximum `100`** (values outside `[1,100]` → `422`).
- Response `metadata`: `{ "page": 1, "page_size": 20, "total": 137 }`. `data` is the current page's array; use `total`/`page_size` to compute page count client-side — there is no `has_next`/`next_page` field.

**Timestamps.** Every timestamp field is an ISO-8601 datetime string with timezone (Pydantic serializes `datetime` as e.g. `"2026-09-20T14:03:11.123456+00:00"`), always UTC-based. Treat every timestamp field as nullable unless a schema below marks it non-nullable.

**ID formats.** Every resource id (`account_id`, `location_id`, `review_id`, `post_id`, etc.) is a UUID v4 string, used directly as FastAPI/Pydantic path parameters (an invalid UUID in a path segment produces FastAPI's own `422`, not a GMB-specific error).

**Enum / string conventions.** Most enum-shaped fields (`workflow_status`, `post_type`, `cta_action_type`, sync-status fields) are transmitted as plain uppercase strings (e.g. `"APPROVED"`, `"UPDATE"`, `"BOOK"`). Request-body enum fields (`post_type`, `cta_action_type`, `AutomationSettingsUpdateRequest.status`) are structurally validated by FastAPI — an unrecognized value is rejected with `422` before any service code runs. Some response fields (documented per-field below) are typed as **plain strings**, not backend enums, specifically because they mirror Google's own growing enums (e.g. `google_reply_state`, `business_status`) — never build a frontend `switch` that assumes an exhaustive, closed set for those specific fields.

**CORS.** gmb-service (via the shared `create_app` factory) enables CORS with `allow_credentials=True`, `allow_methods=["*"]`, `allow_headers=["*"]`, and `allow_origins` taken from the `CORS_ORIGINS` environment variable (empty list by default — i.e. **no origins are allowed until an environment explicitly configures them**). Confirm the deployed environment's `CORS_ORIGINS` includes the frontend's origin before assuming direct browser calls will work; this document cannot state the deployed value since it is environment-specific configuration, not code.

---

## 3. Authentication

### Connect flow (Google account linking)

1. **Frontend, already logged into Sendlo (has a Sendlo access token)**, calls `POST /gmb/oauth/connect` with an optional `platform`. The response's `data.authorization_url` is Google's OAuth consent URL — redirect/open the browser to it (web: full-page redirect or popup; mobile: system browser / in-app browser). A restricted account (deletion requested or in progress) gets 403 `ACCOUNT_RESTRICTED`; 503 `TEMPORARILY_UNAVAILABLE` while that can't be confirmed (H1.3). The same applies to `GET /gmb/accounts/{account_id}/locations`, `POST /gmb/locations/{id}/enable`, `PUT /gmb/locations/{id}/automation`, `POST /gmb/locations/{id}/automation/consent`, `PUT /gmb/locations/{id}/automation/posts` and `POST /gmb/locations/{id}/automation/posts/consent`; disabling and revoking stay available.

   **Since 2026-11-25 (H1), the same 403 and 503 apply to every write or Google action:**
   - posts: generate, edit, approve, restore, publish, Google update and delete, verify, mark-not-published, schedule;
   - replies: generate, regenerate, edit, approve, publish;
   - photos: upload, retry, sync, delete;
   - review sync;
   - audits and audit schedules: create, update, resume, delete;
   - post series: create, update, resume, delete;
   - owner services, business context and logo, audit actions, and fixes.

   This also holds on a location that was enabled before the deletion started. These stay available: every `GET` except location discovery, disconnect, disable, consent revoke, pausing audit schedules and post series, skipping an occurrence, discarding a post, unscheduling, and rejecting or cancelling a fix.
2. The user approves (or denies) access on Google's consent screen.
3. **Google redirects the browser** to `GET /gmb/oauth/callback?code=...&state=...` (or `?error=...` on denial) — this call is made by the browser itself, not by frontend JS, and requires no `Authorization` header.
4. gmb-service completes the exchange server-side and **302-redirects the browser** to one of three fixed, backend-configured URLs (never client-supplied — cannot become an open redirect) based on the `platform` originally passed to `connect`:
   - `GMB_CONNECT_WEB_REDIRECT_URL` (default `http://localhost:3000/gmb/callback`)
   - `GMB_CONNECT_IOS_REDIRECT_URL` (default `sendlo://gmb/callback`)
   - `GMB_CONNECT_ANDROID_REDIRECT_URL` (default `sendlo://gmb/callback`)

   The redirect always carries a `?gmb=<status>` query param, plus `&reason=<reason>` on failure:
   | `gmb` value | `reason` value | Meaning |
   |---|---|---|
   | `connected` | — | Account linked successfully |
   | `failed` | `denied` | User declined consent on Google's screen |
   | `failed` | `oauth_error` | Google returned a different `error` param, or an unclassified exception occurred |
   | `failed` | `invalid_state` | Missing `code`/`state`, or the `state` was invalid/expired/already used |
   | `failed` | `gmb_already_connected` | This Google identity is already connected to a **different** Sendlo user |
   | `failed` | `token_exchange_failed` | Google's token exchange call itself failed — or (Task 9B) a reconnect that met the revocation of an earlier disconnect and whose new grant Google no longer accepts; connecting again works |
   | `failed` | `account_restricted` | The Sendlo account is being deleted (deletion requested, or an admin deletion in progress). Nothing was exchanged or stored (H1.3, 2026-11-24) |
   | `failed` | `temporarily_unavailable` | The account's restriction state couldn't be confirmed; nothing was exchanged. Try again shortly |

   **The redirect never carries the OAuth `code`, an access token, or any secret** — only this bare status/reason pair. The frontend's callback landing page should read `gmb`/`reason` from the URL and show success/failure UI accordingly, then route the user back into the app (e.g. to the location picker).
5. Frontend then calls `GET /gmb/accounts` (authenticated) to confirm the new account and proceed to location discovery.

### Authenticated API requests

Every non-callback GMB endpoint requires `Authorization: Bearer <access_token>`. There is no separate "GMB session" — it is the same Sendlo access token used for every other service.

### Expired / invalid JWT behavior

- Missing `Authorization` header → `401` (`UNAUTHORIZED`, message `"Missing bearer token"`).
- Expired token → `401` (message `"Token has expired"`).
- Malformed/invalid signature/wrong issuer-audience → `401` (message `"Invalid authentication token"`).
- A valid **refresh** token used where an access token is required → `401` (message `"Access token required"`).

Frontend should treat any `401` from a GMB endpoint the same way it treats a `401` from any other Sendlo service: attempt the existing app-wide token refresh flow, then retry once; on a second `401`, force re-login. GMB endpoints do not have a bespoke 401-handling contract distinct from the rest of the platform.

### Forbidden responses

gmb-service **does not use `403`/`ForbiddenException` for cross-user resource access.** Every ownership check (a location/review/reply/post belonging to a *different* Sendlo user) returns a plain **`404`**, not `403` — see `LocationService`, `ReviewQueryService`, `GmbReplyGenerationService`, `GmbPostGenerationService`/`GmbPostPublishingService`'s repository-level `get_owned_by_user` queries, every one of which is scoped by `user_id` in the SQL `WHERE`/`JOIN` itself, so a mismatched owner is indistinguishable from a nonexistent id. **Do not build a "you don't have permission" UI branch keyed off a GMB `403`** — a resource that belongs to someone else looks exactly like a resource that doesn't exist.

The one `403` you may see from this path is `UsageLimitExceededException` (`USAGE_LIMIT_EXCEEDED`), a platform-wide plan-limit error class — it is not currently wired into any GMB endpoint (no GMB route raises it as of this audit), but the frontend's generic error handling should still recognize the error code platform-wide.

---

## 4. Complete GMB endpoint catalog

All paths below are relative to `/api/v1` (i.e. prepend `/api/v1` for the real URL). "Auth" = `Authorization: Bearer` required unless noted. Status codes shown are the **success** status; see §16 for the shared error-status table.

| Method | Path | Purpose | Auth | Rate limit (scope) | Success |
|---|---|---|---|---|---|
| POST | `/gmb/oauth/connect` | Start Google OAuth flow, get authorization URL | ✅ | 10/60s (`gmb-oauth-connect`) | 200 |
| GET | `/gmb/oauth/callback` | Google's redirect target (browser only) | ❌ public | 20/60s (`gmb-oauth-callback`) | 302 redirect |
| GET | `/gmb/accounts` | List the user's connected Google accounts | ✅ | none | 200 |
| POST | `/gmb/accounts/{account_id}/disconnect` | Disconnect a Google account | ✅ | none | 200 |
| GET | `/gmb/accounts/{account_id}/locations` | Discover (live) + list locations under an account. `409 ACCOUNT_DISCONNECTED` for a disconnected account (no Google call); `409 GOOGLE_AUTH_FAILED` when Google rejects the stored authorization (§16) | ✅ | 10/60s (`gmb-locations-discover`) | 200 |
| POST | `/gmb/locations/{location_id}/enable` | Opt a location into automation + trigger profile sync | ✅ | 30/60s (`gmb-locations-enable`) | 200 |
| POST | `/gmb/locations/{location_id}/disable` | Opt a location out | ✅ | 30/60s (`gmb-locations-disable`) | 200 |
| GET | `/gmb/locations/{location_id}/context` | Get admin-managed business context | ✅ | none | 200 |
| PUT | `/gmb/locations/{location_id}/context` | Upsert business context (partial merge) | ✅ | none | 200 |
| POST | `/gmb/locations/{location_id}/logo` | GMB-10D.2 — upload the location's owner logo (`multipart/form-data`, field `file`); backend-only so far, no UI yet (§27.11) | ✅ | multipart | 200 |
| GET | `/gmb/locations/{location_id}/logo` | GMB-12G-4 — owner-only preview of the logo posts use (raw `image/png`, not the envelope; 404 when none) | ✅ | none | 200 |
| DELETE | `/gmb/locations/{location_id}/logo` | GMB-10D.2 — remove the location's owner logo (idempotent) | ✅ | none | 200 |
| GET | `/gmb/locations/{location_id}/services` | GMB-11G — merged read-only Google + owner service pool (§27.15, "Owner service catalog") | ✅ | none | 200 |
| POST | `/gmb/locations/{location_id}/owner-services` | GMB-11G — add 1–50 owner services; returns `{created, skipped}` (§27.15) | ✅ | 30/60s shared (`gmb-owner-services-write`) | 200 |
| PATCH | `/gmb/owner-services/{owner_service_id}` | GMB-11G — edit `name`/`description`/`active` (§27.15) | ✅ | 30/60s shared (`gmb-owner-services-write`) | 200 |
| DELETE | `/gmb/owner-services/{owner_service_id}` | GMB-11G — delete an owner service (§27.15) | ✅ | 30/60s shared (`gmb-owner-services-write`) | 200 |
| GET | `/gmb/locations/{location_id}/automation` | Get review-reply automation settings | ✅ | none | 200 |
| PUT | `/gmb/locations/{location_id}/automation` | Update review-reply automation settings | ✅ | none | 200 |
| POST | `/gmb/locations/{location_id}/automation/consent` | GMB-9D — grant explicit 4–5★ auto-reply consent (§27.2) | ✅ | 20/60s (`gmb-automation-consent-grant`) | 200 |
| POST | `/gmb/locations/{location_id}/automation/consent/revoke` | GMB-9D — revoke that consent (§27.2) | ✅ | 20/60s (`gmb-automation-consent-revoke`) | 200 |
| GET | `/gmb/locations/{location_id}/automation/posts` | GMB-12H-2 — read series-post auto-approval mode + consent (§27.18) | ✅ | none | 200 |
| PUT | `/gmb/locations/{location_id}/automation/posts` | GMB-12H-2 — set `post_mode` (`APPROVAL_REQUIRED`/`AUTO_SERIES`) (§27.18) | ✅ | 20/60s (`gmb-post-automation-mode`) | 200 |
| POST | `/gmb/locations/{location_id}/automation/posts/consent` | GMB-12H-2 — grant post auto-approval consent (§27.18) | ✅ | 20/60s (`gmb-post-automation-consent-grant`) | 200 |
| POST | `/gmb/locations/{location_id}/automation/posts/consent/revoke` | GMB-12H-2 — revoke it (§27.18) | ✅ | 20/60s (`gmb-post-automation-consent-revoke`) | 200 |
| GET | `/gmb/locations/{location_id}/reviews` | List reviews for a location (paginated) | ✅ | none | 200 |
| GET | `/gmb/reviews/{review_id}` | Get one review | ✅ | none | 200 |
| POST | `/gmb/locations/{location_id}/sync` | Queue a manual review sync (async, not inline) | ✅ | 30/60s (`gmb-reviews-sync`) | 200, or 409 if the location isn't currently runnable (disabled, account disconnected, or Content expired) — see the note right below this table |
| POST | `/gmb/reviews/{review_id}/reply` | Generate an AI reply (idempotent — returns existing if present) | ✅ | 20/60s (`gmb-reply-generate`) | 200 |
| POST | `/gmb/reviews/{review_id}/reply/regenerate` | Force a new AI reply attempt | ✅ | 20/60s (`gmb-reply-generate`, shared) | 200 |
| GET | `/gmb/reviews/{review_id}/reply` | Get current reply draft/status | ✅ | none | 200 |
| PUT | `/gmb/reviews/{review_id}/reply` | Owner edits the reply text | ✅ | 30/60s (`gmb-reply-edit`) | 200 |
| POST | `/gmb/reviews/{review_id}/reply/approve` | Owner approves current reply text | ✅ | 30/60s (`gmb-reply-approve`) | 200 |
| POST | `/gmb/reviews/{review_id}/reply/publish` | Publish approved reply to Google (no body) | ✅ | 10/60s (`gmb-reply-publish`) | 200 |
| POST | `/gmb/locations/{location_id}/posts/generate` | Generate an AI Local Post draft | ✅ | 20/60s (`gmb-post-generate`) | 200 |
| GET | `/gmb/locations/{location_id}/posts` | List Local Post drafts for a location (paginated) | ✅ | none | 200 |
| GET | `/gmb/posts/{post_id}` | Get one Local Post draft | ✅ | none | 200 |
| PUT | `/gmb/posts/{post_id}` | Owner edits the post (full replace) | ✅ | 30/60s (`gmb-post-edit`) | 200 |
| POST | `/gmb/posts/{post_id}/approve` | Owner approves current post content | ✅ | 30/60s (`gmb-post-approve`) | 200 |
| POST | `/gmb/posts/{post_id}/publish` | Publish approved post to Google (no body). GMB-10F: also supersedes an active schedule (§27.14) | ✅ | 10/60s (`gmb-post-publish`) | 200 |
| POST | `/gmb/posts/{post_id}/google-update` | GMB-12H-1 — approve new content AND apply it in place to a PUBLISHED post's existing Google post (§27.17) | ✅ | `{title, body, cta_text, cta_action_type, cta_url}` · 10/60s (`gmb-post-google-update`) | 200 |
| DELETE | `/gmb/posts/{post_id}/google` | GMB-12H-1 — delete the exact live Google post; post becomes `UNPUBLISHED` (idempotent, §27.17) | ✅ | none · 10/60s (`gmb-post-google-unpublish`) | 200 |
| POST | `/gmb/posts/{post_id}/discard` | POST-MGMT-2 — set an unpublished post aside; post becomes `DISCARDED` (row kept, active schedule cancelled) (§8 "Discard and restore") | ✅ | none · 30/60s (`gmb-post-discard`) | 200 |
| POST | `/gmb/posts/{post_id}/restore` | POST-MGMT-2 — `DISCARDED` → `GENERATED`/`EDITED` (back to review; never approves, schedules or publishes) | ✅ | none · 30/60s (`gmb-post-discard`) | 200 |
| POST | `/gmb/posts/{post_id}/verify-publication` | GMB-12I-1 — "Check Google" for a PUBLISH_UNKNOWN post (read-only on Google, §27.19) | ✅ | none · 5/60s (`gmb-post-verify-publication`) | 200 |
| POST | `/gmb/posts/{post_id}/mark-not-published` | GMB-12I-1 — after a recent NOT_FOUND check, owner-confirmed PUBLISH_UNKNOWN → PUBLISH_FAILED (§27.19) | ✅ | `{confirm: true}` · 5/60s (`gmb-post-mark-not-published`) | 200 |
| POST | `/gmb/posts/{post_id}/schedule` | GMB-10F — schedule an APPROVED Update post once, for a future local time (§27.14) | ✅ | `{scheduled_for_local, time_zone?}` · 10/60s (`gmb-post-schedule`) | 200 |
| PUT | `/gmb/posts/{post_id}/schedule` | GMB-10F — reschedule (same row, optimistic `version`) | ✅ | `{scheduled_for_local, time_zone?, version}` · 10/60s (`gmb-post-reschedule`) | 200 |
| DELETE | `/gmb/posts/{post_id}/schedule` | GMB-10F — cancel a SCHEDULED schedule (idempotent) | ✅ | none · 20/60s (`gmb-post-schedule-cancel`) | 200 |
| POST | `/gmb/locations/{location_id}/post-series` | GMB-10G — create a recurring post series (§27.15); optional `Idempotency-Key` header (replay-safe create) | ✅ | structured recurrence + template · 10/60s (`gmb-post-series-create`) | 200 |
| GET | `/gmb/locations/{location_id}/post-series` | GMB-10G — list series at a location (paginated) | ✅ | none | 200 |
| GET | `/gmb/post-series/{series_id}` | GMB-10G — get one series | ✅ | none | 200 |
| PUT | `/gmb/post-series/{series_id}` | GMB-10G — partial edit, optimistic `version` | ✅ | `{version, ...}` · 20/60s (`gmb-post-series-update`) | 200 |
| DELETE | `/gmb/post-series/{series_id}` | GMB-10G — cancel a series (idempotent) | ✅ | none · 10/60s (`gmb-post-series-state`) | 200 |
| POST | `/gmb/post-series/{series_id}/pause` | GMB-10G — pause a series (idempotent) | ✅ | none · 10/60s (`gmb-post-series-state`) | 200 |
| POST | `/gmb/post-series/{series_id}/resume` | GMB-10G — resume a paused series | ✅ | none · 10/60s (`gmb-post-series-state`) | 200 |
| GET | `/gmb/post-series/{series_id}/occurrences` | GMB-10G — paginated occurrence history | ✅ | `status?` query | 200 |
| POST | `/gmb/post-series/{series_id}/occurrences/{occurrence_id}/skip` | GMB-10G — skip one occurrence (idempotent) | ✅ | none · 20/60s (`gmb-post-series-skip`) | 200 |

**This is the complete, verified endpoint surface — re-verified 2026-10-04 against `main` @ `ce3da4a` (52 creator routes + the browser-only OAuth callback, generated from the service's OpenAPI schema; see [`frontend-handbook/23-endpoint-index.md`](frontend-handbook/23-endpoint-index.md)).** The six owner-services/consent rows (previously only in §27.2/§27.15) and the four GMB-12H-2 post-automation rows (previously only in §27.18) were added to this table during that re-verification. The original audit's note that "there is no `PATCH` or `DELETE` verb anywhere in this API" is **no longer true**: `DELETE` exists on `/gmb/locations/{id}/logo`, `/gmb/posts/{id}/schedule`, `/gmb/posts/{id}/google` (GMB-12H-1), `/gmb/post-series/{id}` and `/gmb/owner-services/{id}`, and `PATCH` on `/gmb/owner-services/{id}`. Edits of posts/replies/context/series still use `PUT` (see §11 and §23). Mobile-specific guidance (deep link, `504` handling for synchronous AI generation) is in §27.16 and [`frontend-integration/14-gmb.md`](frontend-integration/14-gmb.md). GMB-12H-1 (2026-10-03) added two routes — `POST /gmb/posts/{id}/google-update` and `DELETE /gmb/posts/{id}/google` (47 creator routes) — see §27.17.

**`POST /gmb/locations/{id}/sync` eligibility gate.** Before queueing, the backend checks the SAME three conditions the review-sync worker itself requires to ever pick the location up: `enabled`, the owning Google account `connected`, and `google_location_resource` present (i.e. Business Profile Content not expired). A location failing any of them is refused outright — `409`, `{code:"CONFLICT", message:"This location can't be synced right now"}` — never silently queued into a `PENDING` the worker could never resolve. Deliberately **not** gated on `is_verified`: reading reviews has never required a verified location.

Per-endpoint detail (request/response bodies, validation, conflict/not-found behavior) is in §5–§14 below, organized by resource rather than repeated 26 times.

---

## 5. Exact request schemas

All request schemas use `extra: "forbid"` (Pydantic `model_config`) **except** `BusinessContextUpsertRequest` — an unrecognized field in any other request body is rejected with `422`.

### `ConnectRequest` — `POST /gmb/oauth/connect`
| field | type | required | nullable | default | allowed values |
|---|---|---|---|---|---|
| `platform` | string | no | no | `"web"` | `"web" \| "ios" \| "android"` |

Body is optional entirely — `POST /gmb/oauth/connect` with no body at all defaults to `platform: "web"`.

### `BusinessContextUpsertRequest` — `PUT /gmb/locations/{id}/context`
Every field optional; **omitted fields are left unchanged** (server-side `exclude_unset`, not full-replace — the one exception to the "PUT is full replace" rule elsewhere in this API). Sending a field explicitly as `null` **does** clear it (it is "set", just to `null`) — this is different from omitting the key. `extra` is not forbidden on this one schema (unrecognized keys are silently ignored by Pydantic's default behavior, not rejected).

| field | type | required | nullable | default | max length | notes |
|---|---|---|---|---|---|---|
| `business_name` | string | no | yes | unset | **255** | |
| `category` | string | no | yes | unset | **255** | |
| `description` | string | no | yes | unset | — (unlimited text) | |
| `brand_tone` | string | no | yes | unset | **255** | |
| `language` | string | no | yes | unset | **16** | BCP-47-ish free text, e.g. `"en"`. **`null` resets it to `"en"`** — see below; it is never stored as `null` |
| `brand_instructions` | string | no | yes | unset | — (unlimited text) | |
| `forbidden_topics` | string[] | no | yes | unset | **255 per element** | the array itself has no length limit; each element is validated individually |
| `preferred_phrases` | string[] | no | yes | unset | **255 per element** | same as `forbidden_topics` |
| `sign_off` | string | no | yes | unset | **255** | |
| `escalation_contact` | string | no | yes | unset | **255** | |
| `time_zone` | string | no | yes | unset | **64** | GMB-10F — the owner's default **IANA** timezone for this location (e.g. `"Asia/Kolkata"`); `null` clears it. Only real tz-database names are accepted (`422` for `"+05:30"`, `"IST"`, unknown names). It is the default for new schedules and is **never guessed** from the address, an offset or the browser |

**`language: null` means "reset to `"en"`".** `language` is the one field that cannot be cleared to `null`, because the persisted value is never null (the response always carries a non-null string, see §6). An explicit `null` therefore resets it to the persisted default, `"en"` — it does **not** keep the previous language and does **not** return an error. Omitting the key still leaves the stored language unchanged. Every other nullable field clears to `null` exactly as described above. A frontend that lets the owner empty the language input can keep sending `null`; the response's `language` (`"en"`) is authoritative.

**Length limits are enforced at request validation.** The maximums above count characters (not bytes) and equal the column widths. A value over its limit — including any single over-long element of `forbidden_topics` / `preferred_phrases` — is rejected with **HTTP 422** in the FastAPI/Pydantic-level shape (§6), before anything is written; nothing is truncated or normalised, and the stored context is left unchanged. For example:

```jsonc
// PUT .../context   { "business_name": "<256 characters>" }   →   422
{ "success": false, "message": "Validation failed", "data": null,
  "errors": [ { "field": "body.business_name", "message": "String should have at most 255 characters", "type": "string_too_long" } ],
  "metadata": { "request_id": "..." } }
// list element: "field": "body.forbidden_topics.2"  (the zero-based index of the offending element)
// language:     "field": "body.language", "message": "String should have at most 16 characters"
```

### `AutomationSettingsUpdateRequest` — `PUT /gmb/locations/{id}/automation`
**Full replace** — every field has a default, so a bare `{}` body resets `status` to `AUTOMATION_ENABLED` and the rating range to `3–5` (this is a real behavior, not a hypothetical: sending only `{"status": "AUTOMATION_ENABLED"}` silently resets the rating range too if the caller intended to leave it alone).

| field | type | required | nullable | default | allowed values |
|---|---|---|---|---|---|
| `status` | string | no | no | `"AUTOMATION_ENABLED"` | `"AUTOMATION_ENABLED" \| "AUTOMATION_DISABLED"` |
| `auto_reply_min_rating` | int | no | no | `3` | integer 1–5, validated `min <= max` (else `422`) |
| `auto_reply_max_rating` | int | no | no | `5` | integer 1–5 |

### `GmbReplyEditRequest` — `PUT /gmb/reviews/{id}/reply`
| field | type | required | nullable | max length | notes |
|---|---|---|---|---|---|
| `reply_text` | string | **yes** | no | `GMB_REPLY_AI_OUTPUT_MAX_CHARS` (default 1500) | min length 1 (Pydantic `Field(min_length=1)`); server also rejects <5 chars, control characters (see §6 validation semantics) |

### `GmbPostGenerateRequest` — `POST /gmb/locations/{id}/posts/generate`
| field | type | required | nullable | default | allowed values |
|---|---|---|---|---|---|
| `post_type` | string | **yes** | no | — | `"UPDATE" \| "OFFER" \| "EVENT"` (422 if anything else) |
| `topic` | string | no | yes | `null` | free text |
| `details` | string | no | yes | `null` | free text |
| `cta_text` | string | no | yes | `null` | free display text — **independent of structured CTA**, see §10 |
| `offer_details` | string | no | yes | `null` | **required (non-empty after `.strip()`) when `post_type == "OFFER"`** — else `422 ValidationException` |
| `event_details` | string | no | yes | `null` | **required (non-empty after `.strip()`) when `post_type == "EVENT"`** — else `422 ValidationException` |

**Manual topic relevance (GMB-12G-1).** A manual `topic` must reasonably relate to the business (its Google category, its Google/Sendlo services and description). It need not be a listed service — educational, seasonal, advice and trend topics connected to the business are fine. When the AI judges the topic clearly unrelated (e.g. a salon asked about programming), the request fails with **422** and an error item `{"code": "VALIDATION_ERROR", "message": "…", "block_reason": "TOPIC_UNRELATED"}`; no post and no image are created (internally a FAILED attempt records `rejection_reason: unrelated_topic`). Repeating the exact same topic (case/whitespace-insensitive) at that location within `GMB_POST_UNRELATED_TOPIC_BLOCK_DAYS` (default 30) returns the same 422 immediately, without an AI call; a reworded topic is judged again. `block_reason` is an additive field on the error item — 11F blocks (`NO_TOPIC_AVAILABLE`) now carry it too; `code` and `message` are unchanged. Render from `block_reason` when you recognise it, else the message. GMB-12G-4 (`products/Sendlo`): `gmbBlockReason` in `src/lib/gmbErrors.ts` is the only reader; `TOPIC_UNRELATED` shows "This topic doesn't appear to relate to this business. Try a topic connected to your services, customers, seasonal advice, or business expertise." in both the post-generate and series forms, and occurrences with `generation_block_reason: TOPIC_UNRELATED` get plain-language copy too; the raw code is never rendered.

### `GmbPostEditRequest` — `PUT /gmb/posts/{id}` — **CRITICAL: full replacement, see §11**
| field | type | required | nullable | max length | notes |
|---|---|---|---|---|---|
| `title` | string | no | yes | 255 (owner-edit validation) | control characters rejected |
| `body` | string | **yes** | no | `GMB_POST_AI_OUTPUT_MAX_CHARS` (default 1500) | min 10 chars, non-empty, no control chars (`ValidationException` → 422 on violation) |
| `cta_text` | string | no | yes | 255 | free display text, **independent of `cta_action_type`/`cta_url`** |
| `cta_action_type` | string | no | yes | — | `"BOOK" \| "ORDER" \| "SHOP" \| "LEARN_MORE" \| "SIGN_UP" \| "CALL"` (422 on any other value, including the deprecated `GET_OFFER`) |
| `cta_url` | string | no | yes | 2048 | see exact per-type rule in §10; must start with `http://` or `https://` when present |

**Every field on this request is evaluated together as one PUT.** Omitting `cta_action_type`/`cta_url` (or sending them as `null`) means **"no structured CTA"** — including **clearing** a previously-set one. See §11.

---

## 6. Exact response schemas

### Error response shape (every non-2xx response body)

```jsonc
{
  "success": false,
  "message": "<human-readable summary>",
  "data": null,
  "errors": [
    // AppException path (most errors):
    { "code": "VALIDATION_ERROR", "message": "..." }
    // RequestValidationError path (malformed request BODY / query / path — FastAPI-level 422):
    // { "field": "body.cta_url", "message": "...", "type": "string_type" }
  ],
  "metadata": { "request_id": "..." } // or null
}
```
Two distinct `422` shapes exist depending on *where* validation failed:
- **FastAPI/Pydantic-level** (malformed JSON, wrong type, missing required field, unrecognized enum value, `extra: forbid` violation, path/query param out of range) → `errors[]` entries shaped `{ "field", "message", "type" }`.
- **Service-level `ValidationException`** (raised from business logic, e.g. missing `offer_details`, invalid structured CTA, post body too short) → `errors[]` entries shaped `{ "code": "VALIDATION_ERROR", "message" }`.

Frontend error handling should read `message` for display and treat `errors[]` as optional field-level detail, not assume one fixed shape across both cases.

### `GmbAccountResponse` — `GET /gmb/accounts` (array), and the `connect`/`disconnect` flow

| field | type | nullable | notes |
|---|---|---|---|
| `id` | UUID | no | |
| `google_user_id` | string | no | Google's OIDC `sub` — opaque, treat as an id, not a display value |
| `email` | string | **yes** | Google may omit this |
| `connected` | bool | no | `false` after disconnect; disconnected accounts are **not** deleted, only flagged. The disconnect also revokes Sendlo's access at Google and then removes the stored tokens; if Google can't be reached, the backend keeps trying on its own. The response is the same either way |
| `token_expires_at` | datetime | **yes** | informational only — frontend should never gate UI on this; token refresh is entirely server-side |
| `created_at` | datetime | no | |

### `GmbLocationResponse` — discovery, enable, disable

| field | type | nullable | notes |
|---|---|---|---|
| `id` | UUID | no | |
| `gmb_account_id` | UUID | no | |
| `google_location_resource` | string | **yes** | internal Google resource path; **`null` once Content retention expires** (see §15) — do not build UI logic that assumes this is always present |
| `display_name` | string | yes | |
| `address` | string | yes | single-line, best-effort formatted |
| `is_verified` | bool | **yes** | **tri-state**: `null` = "not yet determined," **treat identically to `false`** for any "can this location act" gating — never treat `null` as verified |
| `enabled` | bool | no | Sendlo's own selection state, never expires |
| `last_synced_at` | datetime | yes | last discovery pass |
| `created_at` | datetime | no | |
| `phone_number` | string | yes | Google profile field (GMB-2), cleared at Content expiry |
| `website_uri` | string | yes | " |
| `primary_category_name` | string | yes | " |
| `regular_hours` | object | yes | Google's raw `regularHours.periods` structure, not flattened |
| `business_status` | string | yes | **plain string, Google's own growing enum** (e.g. `"OPEN"`, `"CLOSED_PERMANENTLY"`, `"CLOSED_TEMPORARILY"`) — never assume a closed set |
| `place_id` | string | yes | |
| `last_profile_synced_at` | datetime | yes | only updates on a *successful* profile sync |
| `profile_sync_status` | string enum | no | `"PENDING" \| "OK" \| "FAILED" \| "EXPIRED"` |
| `profile_sync_error` | string | yes | sanitized message, never raw Google response/token |
| `review_sync_status` | string enum | no | `"PENDING" \| "OK" \| "PARTIAL" \| "FAILED"` — **`PENDING` means "never synced, OR a sync is currently queued/running"**, not only "never synced" (see the note below) |
| `last_review_sync_at` | datetime | yes | |
| `next_review_sync_at` | datetime | yes | when the worker will next attempt a sync — **not a promise reviews will change, and not a reliable "just queued" signal either**: it is written both at queue time and at completion, so a naive "did this change" check cannot tell those two apart. Use `review_sync_status` for that instead (see below) |
| `last_review_sync_error` | string | yes | sanitized |

**Observing whether a queued sync has finished.** A successful `POST /gmb/locations/{id}/sync` atomically sets `review_sync_status = PENDING` (alongside `next_review_sync_at`). The review-sync worker later overwrites `review_sync_status` with a real terminal value — `OK`, `PARTIAL`, or `FAILED` — exactly as it already does for its own scheduled (non-manual) passes. The frontend's own polling pattern: after queueing, re-`GET` `/gmb/accounts/{account_id}/locations` (still the only read of this field; rate-limited 10/60s, so only on an explicit user action, never a timer) and treat the sync as finished the moment `review_sync_status` is anything other than `PENDING`. The worker wakes roughly every 60s (`GMB_REVIEW_SYNC_POLL_INTERVAL_SECONDS`, default) to look for due work, so a check immediately after queueing may still legitimately show `PENDING` for up to about a minute, plus however long the sync itself takes.

**Explicitly hidden from this response** (never assume available): `google_account_resource` (internal, but note it's a *different* field from `google_location_resource`, which IS exposed).

### `BusinessContextResponse` — `GET/PUT /gmb/locations/{id}/context`

Same fields as the request (see §5) plus:
| field | type | nullable | notes |
|---|---|---|---|
| `gmb_location_id` | UUID | no | |
| `created_by_admin_id` | UUID | **yes** | always `null` in the current phase — admin-service integration for this field doesn't exist yet (route hardcodes `admin_id=None`) |
| `updated_at` | datetime | no | |
| `time_zone` | string | **yes** | GMB-10F (additive) — the owner's default IANA timezone, `null` until set (§27.14) |
| `has_logo` | boolean | no | GMB-10D.2 (additive, read-only) — whether the location has an owner logo. **Not settable via `PUT .../context`** (`extra: forbid` still applies; use the logo endpoints, §27.11). The logo's storage key/URL is never returned |
| `logo_processing_status` | string | yes | GMB-12G-4 (additive, read-only) — `"TRANSPARENT_ORIGINAL" \| "BACKGROUND_REMOVED" \| "BACKGROUND_KEPT" \| "FAILED"`, or `null` when there is no logo or the logo predates processing (it is prepared on its first post image). Translate to plain language; never render the raw value. No other processing detail is exposed |
| `language` | string | no | **not nullable in the response** even though optional on the request — defaults to `"en"` server-side, and a request `language: null` resets it to `"en"` (§5) |

`GET /gmb/locations/{id}/context` returns **`data: null`** (still `success: true`, `200`) if no context has ever been saved for this location — this is a valid "empty" state, not an error. Frontend must render an empty-state form, not treat `null` data as a failure.

### `AutomationSettingsResponse` — `GET/PUT /gmb/locations/{id}/automation`

| field | type | nullable |
|---|---|---|
| `gmb_location_id` | UUID | no |
| `status` | string enum | no — `"AUTOMATION_ENABLED" \| "AUTOMATION_DISABLED"` |
| `auto_reply_min_rating` | int | no |
| `auto_reply_max_rating` | int | no |

Unlike business context, `GET` here **never returns `null` data** — `GmbAutomationSettingsService.get` auto-creates a default row (`AUTOMATION_ENABLED`, 3–5) on first read via `get_or_create_default`.

### `GmbReviewResponse` — `GET /gmb/locations/{id}/reviews`, `GET /gmb/reviews/{id}`

| field | type | nullable | notes |
|---|---|---|---|
| `id` | UUID | no | |
| `gmb_location_id` | UUID | no | |
| `google_review_id` | string | no | Google's short review id |
| `reviewer_display_name` | string | yes | |
| `reviewer_profile_photo_url` | string | yes | **GMB-9A.** Google-hosted URL of the reviewer's profile photo. Always `null` when `reviewer_anonymous` is `true`, and `null` whenever Google supplied none (or a URL the backend rejected as unusable). See "Review media and reviewer photo" below. |
| `reviewer_anonymous` | bool | yes | |
| `star_rating` | int | yes | 1–5; `null` if Google reported `STAR_RATING_UNSPECIFIED` |
| `comment` | string | yes | the review text itself |
| `google_create_time` | datetime | no | |
| `google_update_time` | datetime | no | |
| `google_reply_comment` | string | yes | **Google's own current reply state** (converges immediately after a successful `publish`, see §14) |
| `google_reply_state` | string | yes | **plain string, Google's own enum** (`PENDING`/`REJECTED`/`APPROVED`/etc. per Google's 2026-04-01 API update) — never assume closed set |
| `google_review_reply_url` | string | yes | |
| `media` | `GmbReviewMediaItem[]` | **no** | **GMB-9A.** Photos/videos the reviewer attached. **Never `null`** — `[]` when the review has none. See below. |
| `reply_state` | string | no | Sendlo's own lifecycle marker, currently always `"DISCOVERED"` in this phase — **not** the same thing as `GmbReplyResponse.workflow_status` (see below); do not conflate the two |
| `last_synced_at` | datetime | no | |

**Explicitly hidden**: `google_review_resource` (internal addressing detail), `google_policy_violation` (raw sub-object, inert pre-Phase-6). **No expiry field is exposed** because an expired review's entire row is hard-deleted — `GET /gmb/reviews/{id}` for an expired review simply **404s**, indistinguishable from "never existed" (see §15).

#### Review media and reviewer photo (GMB-9A)

`media` is the list of photos/videos the reviewer attached, in the order Google returned them. Each `GmbReviewMediaItem`:

| field | type | nullable | notes |
|---|---|---|---|
| `type` | `"IMAGE"` \| `"VIDEO"` | no | `"VIDEO"` if and only if Google supplied a playable video URL; otherwise `"IMAGE"`. Do not infer the type from the URL. |
| `thumbnail_url` | string | no | For an `IMAGE`, the photo itself. For a `VIDEO`, the video's poster frame — **not** playable. Always an `http(s)` URL. |
| `video_url` | string | **yes** | Playable video URL. `null` for every `IMAGE`, non-`null` for every `VIDEO`. |
| `label` | string | **yes** | Caption the reviewer gave the item. Often `null`; treat as optional, plain text (never HTML), at most 255 characters. |

Behavior the frontend can rely on, and what it must not assume:

- **Additive fields.** `reviewer_profile_photo_url` and `media` appear on both `GET /gmb/locations/{id}/reviews` (every item) and `GET /gmb/reviews/{id}`. Existing fields are unchanged. Render nothing extra when `media` is `[]`.
- **No media identifier, format, or attribution field exists.** Google's review media carries none, so the API exposes none; do not key a list on anything but the array index (the list is replaced wholesale on every sync).
- **At most 20 items per review.** The backend keeps the first 20 and drops the rest. It also drops any item without a usable `http(s)` thumbnail URL, so an item you receive always has a `thumbnail_url` you can try to render.
- **Media changes on the next sync, not instantly.** The stored list is overwritten on every review sync (about every 30 minutes per location, or after `POST .../sync`). If the reviewer removes a photo, it disappears from `media` after the next sync — re-`GET` rather than caching a review's media for long.
- **Anonymous reviewers** never have a profile photo (`reviewer_profile_photo_url` is `null` whenever `reviewer_anonymous` is `true`); show your own placeholder avatar.
- **The backend never downloads, proxies, or stores the image/video bytes** — only Google's URLs. Load them directly from the URL in the response.
- **Do not assume Google URLs are permanent.** Google documents no lifetime for these URLs, so an `<img>`/`<video>` that worked earlier may fail later. **Always handle load failure**: use the element's `onerror` (or equivalent) to swap in a neutral placeholder and never let a broken image break the review card's layout. Do not retry in a tight loop, and do not persist these URLs client-side (local storage, your own database, a CDN mirror) — re-fetch the review to get current ones. Mirroring the media would also fall outside Google's Business Profile content-retention rules.

### `GmbReplyStatusResponse` / `GmbReplyResponse` — every reply endpoint

```jsonc
{ "status": "ready" | "none" | "failed", "reply": GmbReplyResponse | null }
```
- `status: "none"` — no reply has ever been generated for this review (`reply: null`). Only possible from `GET .../reply`.
- `status: "failed"` — the *generation call itself* raised an error and returned this shape inline; in practice `generate`/`regenerate`/`edit`/`approve`/`publish` raise an HTTP error instead of returning `"failed"` (see the service code's `_fail` methods, which raise `ExternalServiceException`) — `"failed"` is defensive/theoretical for the current code paths but the frontend TypeScript type should still model it.
- `status: "ready"` — `reply` is populated.

`GmbReplyResponse` fields:
| field | type | nullable | notes |
|---|---|---|---|
| `attempt` | int | no | 1-based attempt counter for this review |
| `reply_text` | string | yes | **the CURRENT effective draft** — the owner's edit if one exists, else the AI's original output. This is what an editor UI should show/prefill. |
| `char_count` | int | yes | of `reply_text` |
| `provider` | string | yes | AI provider name (`"template"` in dev/CI) |
| `model` | string | yes | |
| `created_at` | datetime | no | |
| `workflow_status` | string | **yes** | `"GENERATED" \| "EDITED" \| "APPROVED" \| "PUBLISHED" \| "PUBLISH_FAILED" \| "CONFLICT"` — see §7 |
| `edited_at` | datetime | yes | |
| `approved_text` | string | yes | **frozen snapshot at last approval** — can differ from `reply_text` if edited again afterward (which reverts `workflow_status` to `EDITED`) |
| `approved_at` | datetime | yes | |
| `published_at` | datetime | yes | set **only** once Google's own state is confirmed to match `approved_text` exactly — never on a bare HTTP 200 alone |
| `publish_error` | string | yes | sanitized message |

**Explicitly hidden**: `input_hash`, `input_snapshot`, `error_kind` — internal diagnostics only.

### `GmbPostResponse` — every post endpoint

| field | type | nullable | notes |
|---|---|---|---|
| `id` | UUID | no | |
| `gmb_location_id` | UUID | no | |
| `post_type` | string enum | no | `"UPDATE" \| "OFFER" \| "EVENT"` |
| `title` | string | yes | **original AI-generated title** — never mutated by edit/approve |
| `body` | string | yes | **original AI-generated body** |
| `cta_text` | string | yes | **original AI-generated CTA text** |
| `provider` | string | yes | |
| `model` | string | yes | |
| `created_at` | datetime | no | |
| `status` | string enum | no | POST-MGMT-1 (additive): the AI generation outcome, `"SUCCEEDED" \| "FAILED"`. A `FAILED` attempt has no text and `workflow_status: null` — it is not a draft; see §8 "List views" |
| `workflow_status` | string | **yes** | `"GENERATED" \| "EDITED" \| "APPROVED" \| "PUBLISHED" \| "PUBLISH_FAILED" \| "PUBLISH_UNKNOWN" \| "UNPUBLISHED" \| "DISCARDED"` (POST-MGMT-2) — `null` on a `FAILED` attempt; see §8 |
| `edited_title` | string | yes | owner's edit, or `null` if never edited |
| `edited_body` | string | yes | " |
| `edited_cta_text` | string | yes | " |
| `edited_at` | datetime | yes | |
| `approved_title` | string | yes | frozen at approval |
| `approved_body` | string | yes | **the only field actually sent to Google as `summary`** |
| `approved_cta_text` | string | yes | frozen at approval — **not currently sent to Google** (see §9) |
| `approved_at` | datetime | yes | |
| `published_at` | datetime | yes | set only on Google-confirmed success |
| `publish_error` | string | yes | sanitized |
| `edited_cta_action_type` | string | yes | GMB-8 — owner's structured CTA edit, one of the six action types or `null` |
| `edited_cta_url` | string | yes | GMB-8 |
| `approved_cta_action_type` | string | yes | GMB-8 — frozen at approval, sourced **directly from `edited_cta_action_type`** (no AI-generated fallback exists) |
| `approved_cta_url` | string | yes | GMB-8 |
| `image_status` | string | yes | GMB-10D (additive) — `null` when no thumbnail was requested (feature off, or a pre-10D post); otherwise `"SKIPPED" \| "PENDING" \| "SUCCEEDED" \| "FAILED" \| "EXPIRED"`. A failed/skipped image never affects the post text. GMB-12C: in `remote` mode the generate response returns with `"PENDING"` (the image is produced afterwards by a worker) — poll the post until it leaves `PENDING`; never assume the image exists when generate returns. Not yet consumed by any client (§27.10) |
| `image_url` | string | yes | GMB-10D (additive) — public URL of the generated thumbnail; non-null only when `image_status` is `"SUCCEEDED"` |
| `google_media_status` | string | yes | GMB-10E (additive, read-only) — what happened to the thumbnail when the post was published: `null` until a publish outcome is recorded; `"ATTACHED"` (sent to Google, Google returned a photo item), `"UNCONFIRMED"` (sent, but Google's response carried no media item), `"TEXT_ONLY_NO_IMAGE"` / `"TEXT_ONLY_INELIGIBLE"` / `"TEXT_ONLY_OBJECT_MISSING"` (published text-only, image not usable), `"TEXT_ONLY_MEDIA_REJECTED"` (Google rejected the image, post published text-only). Never a URL, key or bucket. See §27.13 |

| `schedule` | object | yes | GMB-10F (additive, read-only) — the post's latest one-time schedule (§27.14), or `null` when the post was never scheduled **or** its latest schedule was `CANCELLED`. Present on GET/list/edit/approve/publish responses (always `null` on generate) |
| `series` | object | yes | GMB-10G (additive, read-only) — `{series_id, occurrence_id, occurrence_date}` when this post was generated for a recurring series occurrence, else `null` (§27.15). Every non-recurring post has `series: null` |

**Explicitly hidden — confirmed NOT in the schema**: `google_post_resource_id` is **never exposed to the frontend** (internal Google resource addressing detail, same precedent as `google_review_resource`). Do not assume the frontend can reference or display it; also `input_hash`/`input_snapshot`/`error_kind` are hidden, same as replies (GMB-10D likewise hides `image_object_key`, `image_provider`, `image_model` and `image_error_kind`).

**Computing "what the owner is currently drafting"**: unlike replies (which expose a single current-effective `reply_text`), the post response gives you the three-layer stack (`title/body/cta_text` → `edited_*` → `approved_*`) directly — an editor UI should prefill from `edited_*` if non-null, else the original `title/body/cta_text`. There is no single pre-computed "effective" field like `GmbReplyResponse.reply_text`.

---

## 7. Review reply frontend state machine

`workflow_status` on `GmbReplyResponse`, verified against `GmbReplyWorkflowStatus` and `GmbReplyGenerationService`:

```
GENERATED → EDITED → APPROVED → PUBLISHED
                ↑         │  ↘ PUBLISH_FAILED
                │         │  ↘ CONFLICT
                └─────────┴──── (edit() from any of APPROVED/PUBLISHED/PUBLISH_FAILED/CONFLICT → EDITED)
```

| State | Meaning | Allowed frontend actions | Disallowed | Endpoint on action | Error if attempted incorrectly | UI recommendation |
|---|---|---|---|---|---|---|
| *(no reply yet)* | `GET .../reply` → `status: "none"` | Generate | Edit/Approve/Publish (no draft exists) | `POST .../reply` | `edit`/`approve`/`publish` → `404 NOT_FOUND` ("No reply draft exists for this review") | "Generate AI reply" CTA |
| `GENERATED` | Fresh AI draft, untouched by the owner | Edit, **Approve** (backend-permitted — see below), Regenerate | Publish | `PUT .../reply`, `POST .../reply/approve` | Publish → `409 CONFLICT` ("This reply must be approved before it can be published") | Show AI draft with Edit/Approve actions |
| `EDITED` | Owner has changed the text | Edit again, **Approve** (backend-permitted), Regenerate | Publish | same as above | same | Show owner's text; "Approve" enabled |
| `APPROVED` | Owner froze `approved_text` for publishing | Edit (reverts to `EDITED`), Publish | Regenerate, **Approve again** | `POST .../reply/publish` | Regenerate → `409 CONFLICT` ("This reply has already been approved or published. Edit it explicitly before requesting a new AI draft."); **Approve → `409 CONFLICT`** ("This reply has already been approved. Edit it to approve a new version.") | "Publish to Google" CTA; editing available but explicitly reverts approval |
| `PUBLISHED` | Google confirmed the reply matches `approved_text` exactly | Edit (reverts to `EDITED`) | Publish again is a **no-op success** (idempotent short-circuit, no new Google call), Regenerate blocked, **Approve blocked** | `PUT .../reply` to start a new round | Regenerate → `409`; **Approve → `409 CONFLICT`** ("This reply has already been approved. Edit it to approve a new version.") | Show "Published" with `published_at`; Publish button may be safely re-clicked but should be disabled/hidden once state is known |
| `PUBLISH_FAILED` | A publish attempt definitively failed | Edit, **Retry publish** (safe) | Regenerate, **Approve blocked** | `POST .../reply/publish` retries | Regenerate → `409`; **Approve → `409 CONFLICT`** ("This reply has already been approved. Edit it to approve a new version.") | Show `publish_error`; "Retry publish" CTA, always safe |
| `CONFLICT` | Google already has a **different** reply Sendlo refuses to overwrite | Edit → re-Approve → Publish (the *only* path out) | Publish directly, Regenerate, **a bare re-Approve without editing first** | `PUT .../reply` then `POST .../reply/approve` then `POST .../reply/publish` | Publish while still `CONFLICT` → the service raises the terminal `_mark_conflict` `409` again (never silently overwrites); Regenerate → `409`; **a bare Approve (no prior edit) → `409 CONFLICT`** ("Google already has a different reply for this review. Edit and re-approve to publish a new one.") | **Never auto-retry.** Tell the owner Google already has a reply and they must review/edit before republishing (see §14) |

**Approve is server-enforced, not just frontend-hidden (GMB-I3).** `POST .../reply/approve` only ever succeeds from `GENERATED`/`EDITED` — the backend itself checks `workflow_status` before ever freezing `approved_text`/`approved_at`/`approved_by`, independently of whatever the frontend shows. A stale client (a second tab that hasn't re-fetched, or any direct API caller) that attempts to approve an `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT` reply gets the same `409` a fresh client would, and the reply's state is left completely untouched — no silent re-freeze, no silent reversion out of a terminal state. The frontend still hides the Approve control outside `GENERATED`/`EDITED` as a UX nicety (fewer round-trips, no flash of an error state), but that hiding is defense in depth on top of the backend's own guard, never a substitute for it.

Backend-verified invariants worth encoding in frontend guards (defense in depth, not a substitute for handling the actual HTTP error):
- `generate` (non-regenerate) is **idempotent** — calling it when a draft already exists just returns the existing draft, no new attempt, no error.
- `regenerate` is blocked (`409`) once the draft is `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT` — only `edit()` can move it back to `EDITED` first.
- **`approve` is blocked (`409 CONFLICT`) once the draft is `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT`** — same recovery rule as `regenerate`: only `edit()` can move it back to `EDITED` first, then `approve()` succeeds again. The `CONFLICT` case gets the same conflict-specific message `publish()` already uses for that state, not the generic one.
- A maximum of `GMB_REPLY_AI_MAX_ATTEMPTS_PER_REVIEW` (default 5) generation attempts per review — exceeding it returns `429 RATE_LIMITED` ("You have reached the maximum number of generation attempts for this review"), **distinct from** the per-minute rate limit in §17.
- `publish` never accepts a request body — it always publishes the exact `approved_text` frozen at approval time.

---

## 8. Local Post frontend state machine

`workflow_status` on `GmbPostResponse`, verified against `GmbPostWorkflowStatus` and `GmbPostPublishingService`:

```
GENERATED → EDITED → APPROVED → PUBLISHED
                ↑         │  ↘ PUBLISH_FAILED (retryable via publish)
                │         │  ↘ PUBLISH_UNKNOWN (NOT retryable via publish — edit() only)
                └─────────┴──── (edit() from APPROVED/PUBLISHED/PUBLISH_FAILED/PUBLISH_UNKNOWN/UNPUBLISHED → EDITED)

GMB-12H-1 (explicit owner actions on a PUBLISHED post, §27.17):
PUBLISHED ── POST .../google-update ──→ PUBLISHED   (same Google post, changed in place)
PUBLISHED ── DELETE .../google ───────→ UNPUBLISHED (edit-only; a new version becomes a NEW Google post)

POST-MGMT-2 (explicit owner actions on an unpublished post):
GENERATED / EDITED / APPROVED / PUBLISH_FAILED ── POST .../discard ──→ DISCARDED
DISCARDED ── POST .../restore ──→ EDITED (if the owner edited it) else GENERATED
```

| State | Meaning | Allowed actions | Disallowed | Endpoint | Error if wrong | UI recommendation |
|---|---|---|---|---|---|---|
| `GENERATED` | Fresh AI draft | Edit, **Approve** (backend-permitted — see below) | Publish | `PUT .../posts/{id}`, `POST .../posts/{id}/approve` | Publish → `409` ("This post must be approved before it can be published") | Show draft, Edit/Approve actions |
| `EDITED` | Owner changed content | Edit again, **Approve** (backend-permitted) | Publish | same | same | |
| `APPROVED` | Owner froze approved content | Edit (reverts to `EDITED`), Publish | **Approve again** | `POST .../posts/{id}/publish` | **Approve → `409 CONFLICT`** ("This post has already been approved. Edit it to approve a new version.") | "Publish" CTA enabled only for `post_type: "UPDATE"` (see §9) |
| `PUBLISHED` | Google confirmed the post was created matching approved content | Edit (reverts to `EDITED`, **clears** the stored Google resource reference so a future publish creates a brand-new post — **unchanged by GMB-12H-1**). GMB-12H-1: **Update on Google** when `can_update_on_google`, **Unpublish from Google** when `can_unpublish_from_google` (§27.17) | Publish again is an idempotent no-op, **Approve blocked** | `PUT .../posts/{id}`, `POST .../posts/{id}/google-update`, `DELETE .../posts/{id}/google` | **Approve → `409 CONFLICT`** ("This post has already been approved. Edit it to approve a new version.") | Show "Published" and warn that a normal edit does **not** change the live Google post; offer the two GMB-12H-1 actions only from the backend flags |
| `UNPUBLISHED` | GMB-12H-1: the owner removed the live post from Google (or Google reported it already gone). `google_deleted_at` is set | **Edit only** (→ `EDITED`; publishing that new version creates a NEW Google post) | Approve, Publish, Update on Google → `409`. Unpublish again → idempotent `200` no-op | `PUT .../posts/{id}` | Approve/Publish → `409 CONFLICT`; `google-update` → `409` `reason: NOT_PUBLISHED` | Show "Removed from Google" with `google_deleted_at`; offer Edit only |
| `DISCARDED` | POST-MGMT-2: the owner set the post aside. The row and its text are kept | **Restore only** (→ `GENERATED`/`EDITED`) | Edit, Approve, Publish, Discard again → `409` ("This post was discarded. Restore it first.") | `POST .../posts/{id}/restore` | Restore from any other state → `409` ("Only a discarded post can be restored.") | Show "Discarded"; offer Restore only. Distinct from "Removed from Google" |
| `PUBLISH_FAILED` | A publish attempt **definitively** failed (Google explicitly rejected, or content mismatch after a confirmed create) | Edit, **Retry publish** (always safe — a resource id, if any, is reconciled first) | **Approve blocked** | `POST .../posts/{id}/publish` | **Approve → `409 CONFLICT`** ("This post has already been approved. Edit it to approve a new version.") | Show `publish_error`; "Retry publish" always safe |
| `PUBLISH_UNKNOWN` | **Ambiguous** create outcome — Google *may* have created the post, Sendlo has no resource id to check | **Edit**, and (GMB-12I-1) **Check Google** / **Mark as not published** (§27.19) | **Approve is blocked. Publish is blocked outright — do not offer a "retry" button.** | `PUT .../posts/{id}` | Both **Approve** and Publish → `409` with the **identical** message: *"This post's previous publish outcome could not be confirmed and requires manual verification (check Google Business Profile directly) before it can be edited and republished — it cannot be retried automatically."* (the backend reuses this exact string for both endpoints — a single source of truth, not two messages to keep in sync) | **Show a clear warning**: "We couldn't confirm whether this post was created on Google. Check Google Business Profile directly before editing and republishing. Editing creates a new attempt and does not fix or remove any post that may already exist." Never auto-retry, never silently offer "Publish" — or "Approve" — again. |

**Why `PUBLISH_UNKNOWN` exists and why frontend must respect it**: this is the backend's primary duplicate-prevention invariant. A network failure/timeout/unclassified 5xx/malformed 200 during `create_local_post` means Google's own outcome is genuinely unknown — retrying blindly risks creating a second, duplicate Google post. The backend will not let `POST .../posts/{id}/publish` proceed from this state under any circumstance; **frontend must never implement a client-side workaround** (e.g. calling `edit()` then immediately auto-`approve()`+`publish()` again in a loop) — this is an explicit, accepted risk requiring the owner's informed decision, not something to automate away.

**`approve()` is also blocked from `PUBLISH_UNKNOWN`, server-side (GMB-I3) — this is not optional, and it is not merely a recovery convenience.** Before this was enforced, `approve()` had no state guard at all: a caller could move a `PUBLISH_UNKNOWN` post straight to `APPROVED` without ever calling `edit()` — the only method that clears the (already-`null`) `google_post_resource_id` — and the very next `publish()` call would then see no resource id, treat it as a first attempt, and issue a **second, blind `create_local_post` call**, risking a genuine duplicate Google post. `POST .../posts/{id}/approve` now independently checks `workflow_status` and rejects `PUBLISH_UNKNOWN` with `409` before touching anything, exactly like `publish()` already did — **`edit()` is the only way out of `PUBLISH_UNKNOWN`, full stop, and the backend itself now guarantees this, not just the frontend's hidden button.** Never build a UI or client-side flow that tries to approve-then-publish out of this state; it will always fail, by design.

**Approve is server-enforced, not just frontend-hidden, for every other state too (GMB-I3).** The same independent backend check applies to `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED` above — a stale client or direct API caller gets the identical `409` a fresh client would, and the post's `workflow_status`/`approved_*`/`google_post_resource_id` are left completely untouched by the rejected call. The frontend still hides the Approve control outside `GENERATED`/`EDITED` as a UX nicety, but that is defense in depth on top of the backend's own guard, never a substitute for it.

### List views — `GET /gmb/locations/{id}/posts?status=` (POST-MGMT-1, additive)

`status` is an optional query parameter alongside `page`/`page_size`. **Omitted = the original contract,
unchanged**: every attempt row of the location, newest created first, including `FAILED` generation attempts
(the "empty drafts": no text, `workflow_status: null`). Existing callers (e.g. the mobile app) are unaffected.

With `status`, the list holds only **usable posts** — the AI generation `SUCCEEDED` and the current text
(`edited_body`, else `body`) is not blank — so failed attempts never appear in any view. They stay stored with
their error details and are still readable through `GET /gmb/posts/{id}`. An image still generating
(`image_status: "PENDING"`) never hides a post. `drafts`, `pending`, `attention`, `removed` and `discarded`
are workflow-state views and never overlap. `published` is publication **history** (POST-MGMT-3, below): a
post whose `workflow_status` is `PUBLISHED` appears only there, and a published post whose state later moved
on (e.g. `EDITED`) appears there **and** in its workflow view. Every post in `all` is in `published` or in one
of the workflow views:

| `status=` | `workflow_status` values | Order | UI label |
|---|---|---|---|
| `all` | every usable post | newest created | All |
| `drafts` | `GENERATED`, `EDITED` (not yet approved by the owner) | newest created | Drafts |
| `pending` | `APPROVED` (approved; waiting or scheduled to publish — **not** published) | newest created | Pending |
| `published` | Publication history (POST-MGMT-3): `published_at` set (Google confirmed a publication) and not removed from Google since — whatever the current `workflow_status` (`PUBLISHED`, or e.g. `EDITED` after the owner edited a live post) | **newest `published_at`**, then created | Published |
| `attention` | `PUBLISH_FAILED`, `PUBLISH_UNKNOWN` | newest created | Needs attention |
| `removed` | `UNPUBLISHED` (published, later removed from Google) | newest `published_at` | Removed from Google |
| `discarded` | `DISCARDED` (POST-MGMT-2; set aside by the owner, never published) | newest created | Discarded |

`all` excludes `DISCARDED` posts. The unfiltered (no `status`) list still returns every row, including
`DISCARDED` ones — a client on the original contract sees the raw `workflow_status` value and should render an
unknown value as-is.

Any other value → `422`. `metadata.total` counts the filtered set, so pagination is per view. Ownership and
location scoping are unchanged (another owner's location → `404`).

**Published history after an edit (POST-MGMT-3).** Editing a `PUBLISHED` post moves it to `EDITED` (a new
version to approve and publish) but its earlier version stays live on Google, and `published_at` is kept. Such
a post stays in `published` (and is also in `drafts`/`pending`/`attention` per its state); render its real
`workflow_status` badge next to "Published {published_at}". A post leaves `published` only when it is removed
from Google (a successful `DELETE .../google` recorded after its publication). If the new version is
published, `published_at` becomes that newer publication time — the row stores the latest publication only;
there is no per-publication history.

**History.** Every post Sendlo has published keeps its row: text, the `approved_*` snapshot, CTA,
`published_at` and location. The content-retention sweep clears only `google_post_resource_id` after 30 days;
thumbnails expire after 90 days (`image_status: "EXPIRED"`). So the `published` view pages through **all**
Sendlo-published posts. Posts created directly on Google Business Profile (or by another tool) are **not** in
this list; Sendlo does not import them.

### Discard and restore (POST-MGMT-2, additive)

`POST /gmb/posts/{id}/discard` and `POST /gmb/posts/{id}/restore` take no body and return the updated post.
Both are owner-only (another owner's post → `404`, no token → `401`) and share the `gmb-post-discard` limit
(30/60s). Nothing is ever deleted: a discarded post keeps its row, text, image and history, and is listed under
`status=discarded`.

| From | Discard | Why |
|---|---|---|
| `GENERATED`, `EDITED`, `APPROVED`, `PUBLISH_FAILED` | ✅ → `DISCARDED` | Never live on Google |
| `PUBLISHED`, `UNPUBLISHED`, or **any post with `published_at` set** (e.g. edited after publishing) | `409` — "Only an unpublished post can be discarded. A published post keeps its history; remove it from Google instead." | Publication history is kept; use **Unpublish from Google** (→ `UNPUBLISHED`) to take a live post down. Discarded and Removed from Google are separate states |
| `PUBLISH_UNKNOWN` | `409` — "This post's publication couldn't be confirmed. Check Google first; it can't be discarded until its status is known." | Reconcile first (§27.19 Check Google / Mark as not published → `PUBLISH_FAILED`, then discard) |

- **Schedules.** Discarding cancels the post's active one-time schedule (`schedule` becomes `null` in the
  response). If the scheduler is already publishing it, discard → `409` ("This post is being published by its
  schedule right now and cannot be discarded; …") and nothing changes; re-read the post.
- **Series.** If the post fills an active slot of a post series (awaiting approval or scheduled), that slot is
  skipped (`OWNER_SKIPPED`), the same as the owner skipping it. Ended slots are left alone.
- **Restore** returns the post to review: `EDITED` if the owner had edited it, else `GENERATED`. It must be
  approved again. Restore never approves, schedules or publishes, and it clears any stale Google link fields.
- **AI history.** A discarded post is left out of the recent posts the AI is shown when writing the next post;
  it still counts for service rotation (so the service the owner just rejected isn't proposed again first). A
  restored post counts again.
- **Frontend.** Offer Discard only in the four discardable states and only when `published_at` is null, ask for confirmation, and never retry
  automatically. Offer Restore only for `DISCARDED`. Write only the returned post to the cache and re-read the
  list views (the post moves between views).

---

## 9. Local Post types

| `post_type` | Generation | Edit | Approval | **Publishing** | Notes |
|---|---|---|---|---|---|
| `UPDATE` | ✅ | ✅ | ✅ | ✅ **supported** — maps to Google's `topicType: "STANDARD"` | Only type with a working publish path |
| `OFFER` | ✅ | ✅ | ✅ | ❌ **unsupported** | `publish()` returns `PUBLISH_FAILED` with error: *"Publishing OFFER posts is not currently supported — Google requires structured offer data this product does not capture"* |
| `EVENT` | ✅ | ✅ | ✅ | ❌ **unsupported** | Same shape, error mentions *"event scheduling"* |

**Frontend must not show a "Publish" button/enable the publish action for `OFFER`/`EVENT` posts** — even though the backend *does* respond with a controlled `409`/`502`-class error rather than silently succeeding, the correct UX is to never invite the action in the first place. `offer_details`/`event_details` are free-text AI prompt hints only; they are never parsed into Google's structured `LocalPostOffer`/`LocalPostEvent` objects, so there is no near-term backend path that would make this work without a new backend phase.

---

## 10. Structured CTA frontend contract

Two **entirely independent** CTA concepts exist on a Local Post — do not conflate them:
- **`cta_text`** — free display text (e.g. "Call us today!"). Purely cosmetic string, sent nowhere structured.
- **`cta_action_type` + `cta_url`** — Google's structured `callToAction` object (`actionType` + optional `url`), owner-input-only, **never derived from `cta_text`, and never inferred by the frontend**. The AI never generates a value for these — there is no generation-stage column to fall back to.

Allowed `cta_action_type` values (exactly six, matching `GmbPostCtaActionType` — the deprecated `GET_OFFER` is deliberately excluded and will `422` if sent):
```
BOOK | ORDER | SHOP | LEARN_MORE | SIGN_UP | CALL
```

**URL rule per type** (`validate_structured_cta`):
| `cta_action_type` | `cta_url` |
|---|---|
| `null` | must also be `null` (a URL with no action type is rejected: `"url_without_action_type"`) |
| `BOOK` / `ORDER` / `SHOP` / `LEARN_MORE` / `SIGN_UP` | **required**, non-null (`"url_required_for_action_type"` if missing) |
| `CALL` | **must be absent/`null`** (`"url_must_be_absent_for_call"` if present) — Google uses the location's own phone number instead |

When present, `cta_url` must start with `http://` or `https://`, contain no control characters, and be ≤ 2048 characters — any violation is a `422 VALIDATION_ERROR`.

### Example payloads (`PUT /gmb/posts/{id}` body — only the CTA-relevant fields shown; `body` is still required on every call)

**No CTA:**
```json
{ "body": "...", "cta_action_type": null, "cta_url": null }
```

**BOOK:**
```json
{ "body": "...", "cta_action_type": "BOOK", "cta_url": "https://example.com/book" }
```

**CALL:**
```json
{ "body": "...", "cta_action_type": "CALL", "cta_url": null }
```

Sending `{"body": "...", "cta_action_type": "CALL", "cta_url": "https://example.com"}` is a `422` — CALL must never carry a URL.

---

## 11. Full edit semantics — CRITICAL

**`PUT /gmb/posts/{id}` is a full replacement of every editable field, every time.** There is no partial-PATCH behavior anywhere in the post-editing path (contrast with `PUT /gmb/locations/{id}/context`, which *is* a partial merge — see §5, and do not assume the two PUT endpoints behave the same way).

Concretely, for `GmbPostEditRequest`:
- `title` — omitted or `null` → saved as `null` (**clears** a previously-edited title).
- `cta_text` — omitted or `null` → saved as `null` (**clears** it).
- `cta_action_type` / `cta_url` — omitted or `null` → saved as `null`/`null` (**clears** a previously-set structured CTA entirely).
- `body` — required on every PUT; there is no way to "leave body unchanged" via this endpoint.

**The frontend is responsible for sending the complete intended editable state on every single PUT call** — an editor component must always populate its outgoing payload from its current full local form state (pre-filled from `edited_*` if present, else the original `title`/`body`/`cta_text`, plus whatever CTA is currently selected in the UI), never a diff/delta of just the fields the user touched in this session. A naive "only send what changed" implementation **will silently wipe out the CTA, title, or CTA text** the moment a user edits just the body text and the frontend omits the other fields from that PUT.

`GmbReplyEditRequest` (`PUT /gmb/reviews/{id}/reply`) has a simpler, single-field shape (`reply_text` only) so this risk doesn't apply there in the same way — but note it still fully replaces `reply_text` (there's only one field to replace).

---

## 12. Approval behavior

- **What approval freezes**: for replies, `approved_text` = the current effective text (`edited_text` if set, else `generated_text`) at the moment of approval. For posts, **the complete content stack** — `approved_title`, `approved_body`, `approved_cta_text`, `approved_cta_action_type`, `approved_cta_url` — all frozen simultaneously, even though only `approved_body` (and, for `UPDATE` posts, the CTA pair) is actually sent to Google today; this future-proofs a later phase that publishes more fields.
- **Approved fields cannot be changed directly** — there is no endpoint that edits `approved_*` fields in place. The only way to change what will be published is: `edit()` (which reverts `workflow_status` to `EDITED` and clears the previous approval's *effect*, though the old `approved_*` values remain visible on the row as history until the next approval overwrites them) → `approve()` again.
- **Editing after approval**: calling `PUT .../reply` or `PUT .../posts/{id}` while `workflow_status` is `APPROVED` (or `PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT`/`PUBLISH_UNKNOWN`) **succeeds** and moves `workflow_status` back to `EDITED` — this is the **only** sanctioned way out of those states. It is never an implicit side effect of anything else.
- **Approve itself is gated server-side to `GENERATED`/`EDITED` only (GMB-I3)** — `edit()` above is deliberately unrestricted by state (that is the intended, documented design), but `approve()` is not: calling it while `workflow_status` is `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`CONFLICT` (replies) or `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED`/`PUBLISH_UNKNOWN` (posts) returns `409 CONFLICT` and leaves the row untouched — no `approved_text`/`approved_at`/`approved_by` (or the post equivalents) is re-frozen, no state is silently reverted. See §7/§8 for the exact per-state messages.
- **This enforcement is independent of the frontend.** The frontend hides the Approve control outside `GENERATED`/`EDITED` so an owner never sees a button that would fail — but that is a UX convenience, not the mechanism that actually prevents the transition. A stale client (a second browser tab left open past a state change, a cached page, a retried request after the underlying resource moved on) or a direct API caller receives the identical `409` a fresh client would; the backend re-reads the current persisted `workflow_status` on every call and never trusts what the caller believes the state to be.
- **Which endpoint**: `POST /gmb/reviews/{id}/reply/approve` and `POST /gmb/posts/{id}/approve`.
- **Request body**: **neither approve endpoint takes a body.** Approval always operates on whatever is already the current draft server-side — there is nothing for the frontend to send.
- **Approval never calls Google** — it is a pure local-state transition, safe to call as often as needed, no rate-limit-sensitive external dependency (though it is still rate-limited at 30/60s per the table in §4/§17, same as edit).

---

## 13. Publishing behavior

```
APPROVED (or PUBLISH_FAILED) → POST .../publish → PUBLISHED | PUBLISH_FAILED | PUBLISH_UNKNOWN (posts only) | CONFLICT (replies only)
```

- **Publish endpoints take no request body at all** — `POST /gmb/reviews/{id}/reply/publish` and `POST /gmb/posts/{id}/publish` are both bare `POST`s with an empty body. This is a deliberate, structural anti-bypass property: publishing can **never** consume text supplied outside the approve step. **Never send a JSON body to either publish endpoint** — there is nothing for it to do with one, and doing so provides no way to override the approved snapshot.
- **Frontend must never send new content during publish** — if the user wants to change what gets published, they must `edit()` then `approve()` again first.
- **GMB-12H-1 exception, a different endpoint:** `POST /gmb/posts/{id}/google-update` *does* carry content — sending it is the owner's explicit approval of that content for the already-live Google post. It never creates a Google post and is never a substitute for publish (§27.17).
- **Publish button state**: disable the Publish button whenever `workflow_status` is not in the publishable set for that resource type (replies: `APPROVED`/`PUBLISH_FAILED`/`PUBLISHED`; posts: `APPROVED`/`PUBLISH_FAILED`/`PUBLISHED` — **never** `PUBLISH_UNKNOWN`/`CONFLICT`/`GENERATED`/`EDITED`).
- **Duplicate-click handling**: both services hold a per-resource Redis lock for the whole publish critical section (`gmb-reply-gen:{review_id}` / `gmb-post-publish:{post_id}`) — a second concurrent publish call while one is in flight gets `409 CONFLICT` ("A reply/post operation is already in progress for this ..."). **Still disable the button client-side on click** — the lock is a safety net, not a substitute for not spamming the button; it also protects edit/approve on the same resource, since they share the same lock key.
- **Loading state**: publishing performs a real synchronous Google API call server-side (with internal retry-on-401), so it can take longer than a typical CRUD call — show a loading/spinner state and keep the button disabled until the response returns.
- **Idempotent success**: calling publish again on an already-`PUBLISHED` resource is a safe no-op (returns the current state immediately, no new Google call) — safe to allow, though the UI should normally already have hidden/disabled the button by then.
- **Conflict handling (replies only)**: see §14 — never silently retry.
- **Retry behavior**:
  - **`PUBLISH_FAILED`** (both resource types): **always safe to retry** via the same publish endpoint — this is a *definitive* failure (Google explicitly rejected, or a confirmed-created-but-mismatched result with a resource id to reconcile against). Show a "Retry" CTA.
  - **`PUBLISH_UNKNOWN`** (posts only): **retry is blocked by the backend itself** (`409`) — do not offer a retry button; see §8.

---

## 14. Review reply publishing UI contract

| State (after a publish attempt) | Display | Retry? |
|---|---|---|
| `APPROVED` (pre-publish) | "Ready to publish" | N/A — first attempt |
| `PUBLISHED` | "Published to Google" + `published_at` | No action needed; button disabled/hidden |
| `PUBLISH_FAILED` | Show `publish_error` (sanitized message, safe to display verbatim) + "Retry" | Yes, always safe |
| `CONFLICT` | **"Google already has a different reply for this review."** Explain that Sendlo will not overwrite it. Prompt the owner to review Google's existing reply (visible via `GmbReviewResponse.google_reply_comment`/`google_reply_state` on `GET /gmb/reviews/{id}`) and, if they still want to publish Sendlo's draft, **explicitly edit the text first** (even a no-op edit — re-saving the same text — is enough to satisfy the state machine) and re-approve before publishing again. | **No** — never auto-retry; there is no "force overwrite" option anywhere in this API by design |

**Do not build a "force publish" affordance for `CONFLICT` under any circumstance** — the backend has no endpoint that would accept it, and Google's reply-update semantics (a blind overwrite with no server-side conflict detection of its own) are exactly why Sendlo added this client-side conflict check in the first place.

**A `CONFLICT` reply cannot be directly re-approved or directly re-published, server-side (GMB-I3).** `POST .../reply/approve` on a `CONFLICT` reply returns `409 CONFLICT` with this exact same "Google already has a different reply..." message — calling it does not silently re-freeze the old `approved_text` and does not move the reply out of `CONFLICT`. The **only** sequence that works is the one already described above: `PUT .../reply` (edit — even a no-op re-save) **then** `POST .../reply/approve` **then** `POST .../reply/publish`. Skipping the edit step and calling approve directly is not a shortcut; it fails identically to skipping straight to publish.

---

## 15. Retention behavior

Google Business Profile API policy caps how long Google-sourced ("Content") data may be stored (30 days, backend-enforced via `*_content_retention_days` settings, all capped at 30). Frontend implications:

- **Review media and reviewer photo (GMB-9A)**: `media` and `reviewer_profile_photo_url` are part of the review row, so they follow the review's retention exactly — there is **no separate media retention clock**. When a review expires, its media and photo disappear with it (the review `404`s, below). From the moment a review passes its retention window the API stops returning it (`GET /gmb/reviews/{id}` → `404`, dropped from the list and from `metadata.total`), even if the background cleanup has not physically deleted the row yet.
- **Reviews**: an expired review's **entire row is hard-deleted**, not partially nulled. `GET /gmb/reviews/{id}` for an expired review returns a plain **`404`**, indistinguishable from a review that never existed. A location that goes unsynced past its retention window loses its local review history entirely; the next successful sync re-discovers every review Google still returns as if brand-new (a fresh row, new id). **Never cache/persist a `review_id` client-side across long idle periods and expect it to remain resolvable** — always re-fetch the list rather than deep-linking to a stale id after an extended gap.
- **Locations (profile content)**: `google_location_resource`, `google_account_resource`, and every Google-profile display field (`display_name`, `address`, `phone_number`, `website_uri`, `primary_category_name`, `regular_hours`, `business_status`, `place_id`, `is_verified`) are cleared to `null` **together** once `google_content_expires_at` passes — `GmbLocationResponse` rows are never deleted, just emptied of Google-derived fields, with `profile_sync_status` flipped to `"EXPIRED"`. **A location can legitimately show `enabled: true` with every profile field `null`** — the frontend must render this gracefully (e.g. "Profile data needs refreshing" rather than a broken/blank card) rather than assuming a `null` `display_name` means a data-loading bug.
  - **Automatic refresh (GMB-CONNECTION-1)**: an **enabled** location whose Google account is connected is now refreshed by the backend on its own — the review-sync worker re-fetches the Google profile (the same `locations.get` an enable performs) once the last successful fetch is older than `GMB_PROFILE_REFRESH_INTERVAL_DAYS` (default 7), which re-arms `google_content_expires_at`. Such a location no longer reaches `EXPIRED` just because nobody reopened it. A failing refresh is recorded exactly like an enable-time failure (`profile_sync_status: "FAILED"` + `profile_sync_error`, last good data kept) and retried after a backoff (default 6h). Disabled locations and disconnected accounts are not refreshed and still expire. No response field or endpoint changed.
  - **Retention clock correction (GMB-RETENTION-1)**: `google_content_expires_at` now runs from the **earliest** Google fetch of the Content the location still holds — `min(last discovery, last profile sync) + 30 days` — so refreshing one part (e.g. opening the locations list) never extends older profile fields. The worker re-runs discovery for the account weekly as well, so an enabled location still never expires while active. A location newly added on Google may therefore appear in the locations list on its own, disabled. No response field or endpoint changed.
  - **Recovery**: the location row itself is never deleted and its `id`/`enabled`/business-context/automation-settings survive — but once `google_location_resource` is `null`, no further review sync or profile refresh can run against it automatically. The owner must **re-run discovery** (`GET /gmb/accounts/{account_id}/locations`) to get current data. Because discovery matches rows by the (now cleared) identifier, it **creates a new location row** rather than reconciling back onto the old one: the owner must enable the new row, and anything attached to the old row's `id` (business context, automation settings, owner services, posts, series) stays on the old row. Treat it as "the owner needs to re-select/re-enable the location", never a silent, automatic recovery.
- **Local Posts**: `google_post_resource_id` is never exposed to the frontend anyway (§6), but be aware it too expires server-side and is cleared to `null` internally — this has no direct frontend-visible effect beyond: a `PUBLISHED` post whose Google reference has expired can no longer be safely reconciled by a retry, so if the owner `edit()`s a very old published post, publishing again will always create a **fresh** Google post (GMB-6 has no Google-side post editing in any case — see §8).
- **General rule**: **never assume any Google-derived identifier or content field is permanent.** Always re-fetch (`GET`) before showing a "publish"/"sync" affordance if the cached client-side data could plausibly be more than a few weeks old (e.g. a user returning after a long absence, or a background tab reactivated after days).

---

## 16. Loading / empty / error UX contract

| Scenario | HTTP status | Backend condition | Recommended UI state | Retry/action |
|---|---|---|---|---|
| In-flight request | — | — | Spinner/skeleton, disable the triggering control | — |
| Empty locations list | 200 | `data: []` after `GET /gmb/accounts/{id}/locations` finds nothing (still calls Google live) | "No locations found for this Google account" empty state | Allow re-trigger (subject to 10/60s discover limit) |
| Empty reviews list | 200 | `data: [], metadata.total: 0` | "No reviews yet" empty state | Offer manual sync trigger |
| Review media / reviewer photo fails to load | — (browser-level failure of a Google-hosted URL) | The URL in `media[].thumbnail_url` / `video_url` / `reviewer_profile_photo_url` is unavailable or no longer valid (Google documents no URL lifetime) | Swap in a neutral placeholder via `onerror`; keep the card layout intact; no error toast | Re-`GET` the review to obtain current URLs; never retry in a tight loop |
| Empty posts list | 200 | `data: [], metadata.total: 0` | "No posts yet" empty state | Offer "Generate a post" CTA |
| No business context saved | 200 | `data: null` from `GET .../context` | Render an empty context form, not an error | — |
| `401` | 401 | Missing/expired/invalid JWT | Redirect to login / trigger app-wide token refresh | Refresh once, then force re-login on repeat |
| `403` | 403 | `USAGE_LIMIT_EXCEEDED` only (not currently reachable from any GMB route; not used for ownership) | Plan-upgrade prompt | — |
| `404` | 404 | Resource doesn't exist **or belongs to another user** (indistinguishable — see §3) | "Not found" — do not imply a permissions issue | Navigate back / refresh list |
| `409` | 409 | State-machine violation (publish before approve, **approve from a non-draft state — GMB-I3, see §7/§8/§12**, regenerate after approve, concurrent operation in flight, reply CONFLICT, post PUBLISH_UNKNOWN) | Contextual message per §7/§8/§14 — **never** a generic "try again" toast for `CONFLICT`/`PUBLISH_UNKNOWN` | Depends on specific case — see state-machine tables |
| `422` | 422 | Request-shape or business-rule validation failure (see §6 for the two `errors[]` shapes) | Inline field-level error where mappable, else show `message` | Let the user correct input and resubmit |
| `429` | 429 | Per-minute rate limit (§17) OR reply-generation attempt cap exceeded | "Too many requests — please wait a moment" / for the attempt cap, a distinct "You've reached the maximum number of AI attempts for this review" message | Backoff; do not auto-retry immediately |
| `5xx` / network failure | 500/502 | Unhandled exception (500) or `ExternalServiceException` from a failed Google/AI call (502) | Generic error toast + manual retry affordance | User-initiated retry only, never automatic tight-loop retry |
| `PUBLISH_FAILED` | 502 (raised as `ExternalServiceException` from the publish call itself) | Definitive publish failure | Show `publish_error`, offer Retry | Safe to retry |
| `PUBLISH_FAILED` + `errors[0].code = "GOOGLE_REVIEW_NOT_FOUND"` (reply only) | 502 | Google 404'd the review's read/reply endpoint (see §27.6 — `hold_reason` `GOOGLE_REVIEW_READ_NOT_FOUND` / `GOOGLE_REVIEW_REPLY_NOT_FOUND`). Not proof the review is gone | Show `publish_error`, offer Retry; do **not** hide the review or imply it was deleted | Safe to retry, user-initiated only |
| `PUBLISH_UNKNOWN` | 502 (raised from the publish call) | Ambiguous create outcome | Show warning per §8, **no retry button** | Edit only |
| `CONFLICT` (reply) | 409 (raised from the publish call) | Google already has a different reply | Show conflict message per §14 | Edit + re-approve only |
| Google authorization expired/revoked | **409**, `errors[0].code` = `errors[0].reason` = `GOOGLE_AUTH_FAILED` | Google's token endpoint rejected the stored refresh token (`invalid_grant`), or none is stored. Returned by locations discovery (`GET /gmb/accounts/{id}/locations`), post publish, live-post update/unpublish and photo delete/sync. (Review-reply publishing still reports it as `502` with the same reconnect message; audits record it as a failed audit.) Whichever route hits it, the account is marked `connected: false` in the same moment | Reconnect prompt for that Google account (`POST /gmb/oauth/connect`) — **not** "Sendlo is temporarily unavailable", and **not** the app's 401 session-refresh flow | **Never auto-retry**: it cannot succeed until the owner reconnects |
| Account already disconnected | 409, `errors[0].reason` = `ACCOUNT_DISCONNECTED` | `GET /gmb/accounts/{id}/locations` (and the other live-Google routes) on an account with `connected: false`. No Google call is made | Same reconnect prompt | Never auto-retry |
| Google sign-in temporarily unavailable / misconfigured | 502, `EXTERNAL_SERVICE_ERROR` | Google's token endpoint returned 5xx/429/timed out, or rejected Sendlo's OAuth client (`invalid_client` etc.). The account stays connected | Generic error + manual retry | User-initiated retry only |

Note (GMB invalid_grant fix, 2026-11): before this change a dead refresh token surfaced as a `502` whose message named Google's token endpoint ("unexpected response shape"). Error messages never contain URLs, codes or tokens.

Note: `PUBLISH_FAILED`/`PUBLISH_UNKNOWN`/reply-`CONFLICT` are all reached via the **publish endpoint's HTTP error response** (the service raises after persisting the new state) — the frontend should re-`GET` the resource (or read the error body, which reflects the same terminal state) after a failed publish call to pick up the new `workflow_status`/`publish_error`, rather than assuming the pre-publish state is still current.

---

## 17. Rate limiting

Every limit below is **per client IP**, sliding-window, Redis-backed (`build_rate_limit_dependency`) — not per-user, per-resource, or per-account. A `429` includes `message: "Too many requests. Limit is <N> per <window>s."` and `errors: [{ "code": "RATE_LIMITED", "message": "..." }]`; **no `Retry-After` header or field is sent** — do not build logic that reads one.

| Endpoint | Limit | Window | Scope key | Why |
|---|---|---|---|---|
| `POST /gmb/oauth/connect` | 10 | 60s | `gmb-oauth-connect` | |
| `GET /gmb/oauth/callback` | 20 | 60s | `gmb-oauth-callback` | |
| `GET /gmb/accounts/{id}/locations` | 10 | 60s | `gmb-locations-discover` | Live Google call chain (accounts.list + locations.list per account) |
| `POST /gmb/locations/{id}/enable` | 30 | 60s | `gmb-locations-enable` | DB-only write, generous |
| `POST /gmb/locations/{id}/disable` | 30 | 60s | `gmb-locations-disable` | " |
| `POST /gmb/locations/{id}/sync` | 30 | 60s | `gmb-reviews-sync` | DB-only (queues, doesn't call Google inline) |
| `POST /gmb/reviews/{id}/reply` | 20 | 60s | `gmb-reply-generate` | Real AI provider call |
| `POST /gmb/reviews/{id}/reply/regenerate` | 20 | 60s | `gmb-reply-generate` (**shared with generate**) | " |
| `PUT /gmb/reviews/{id}/reply` | 30 | 60s | `gmb-reply-edit` | DB-only |
| `POST /gmb/reviews/{id}/reply/approve` | 30 | 60s | `gmb-reply-approve` | DB-only |
| `POST /gmb/reviews/{id}/reply/publish` | **10** | 60s | `gmb-reply-publish` | Real Google **write** — most conservative limit of any reply action |
| `POST /gmb/locations/{id}/posts/generate` | 20 | 60s | `gmb-post-generate` | Real AI provider call |
| `PUT /gmb/posts/{id}` | 30 | 60s | `gmb-post-edit` | DB-only |
| `POST /gmb/posts/{id}/approve` | 30 | 60s | `gmb-post-approve` | DB-only |
| `POST /gmb/posts/{id}/publish` | **10** | 60s | `gmb-post-publish` | Real Google **write** |

Endpoints **not** listed above (`GET /gmb/accounts`, `POST /gmb/accounts/{id}/disconnect`, context/automation GET+PUT, `GET /gmb/locations/{id}/reviews`, `GET /gmb/reviews/{id}`, `GET /gmb/locations/{id}/posts`, `GET /gmb/posts/{id}`) have **no GMB-specific rate limit** in the current code.

Frontend implications:
- **Disable buttons for the duration of an in-flight mutating request** — this is the primary defense; the server-side limit is a backstop, not something to rely on for UX.
- **Never build automatic retry loops** against any of these endpoints, especially the two publish endpoints (limit 10/60s — a naive "retry every 2 seconds" loop exhausts the budget in one attempt-cluster and starts returning `429` instead of the real underlying error).
- **`edit`/`approve` share the generation scope's generosity (30/60s) but are separate scopes from `generate`** — a burst of edits cannot exhaust the generate or approve budget and vice versa; no special frontend handling needed beyond standard debounce on rapid-fire edits (e.g. an autosave-on-blur editor).

---

## 18. Frontend data model recommendation

TypeScript interfaces derived directly from the Pydantic schemas audited in §5/§6. `?:` = optional/omittable on write; `| null` = nullable value the API can return.

```typescript
// ---- Envelope ----
interface ApiResponse<T> {
  success: boolean;
  message: string;
  data: T | null;
  errors: Array<{ code?: string; field?: string; message: string; type?: string }>;
  metadata: { request_id?: string; page?: number; page_size?: number; total?: number } | null;
}

// ---- Accounts ----
interface GmbAccount {
  id: string;              // UUID
  google_user_id: string;
  email: string | null;
  connected: boolean;
  token_expires_at: string | null; // ISO datetime — informational only
  created_at: string;
}

// ---- Locations ----
type ProfileSyncStatus = "PENDING" | "OK" | "FAILED" | "EXPIRED";
type ReviewSyncStatus = "PENDING" | "OK" | "PARTIAL" | "FAILED";

interface GmbLocation {
  id: string;
  gmb_account_id: string;
  google_location_resource: string | null;  // null once Content expires
  display_name: string | null;
  address: string | null;
  is_verified: boolean | null;   // tri-state; treat null as unverified
  enabled: boolean;
  last_synced_at: string | null;
  created_at: string;
  phone_number: string | null;
  website_uri: string | null;
  primary_category_name: string | null;
  regular_hours: Record<string, unknown> | null; // Google's raw structure
  business_status: string | null;   // Google's own open enum — do not switch exhaustively
  place_id: string | null;
  last_profile_synced_at: string | null;
  profile_sync_status: ProfileSyncStatus;
  profile_sync_error: string | null;
  review_sync_status: ReviewSyncStatus;
  last_review_sync_at: string | null;
  next_review_sync_at: string | null;
  last_review_sync_error: string | null;
}

// ---- Business context ----
interface GmbBusinessContext {
  gmb_location_id: string;
  business_name: string | null;
  category: string | null;
  description: string | null;
  brand_tone: string | null;
  language: string;          // never null in the response (defaults "en")
  brand_instructions: string | null;
  forbidden_topics: string[] | null;
  preferred_phrases: string[] | null;
  sign_off: string | null;
  escalation_contact: string | null;
  created_by_admin_id: string | null;  // always null in this phase
  updated_at: string;
}

// Partial-merge write — every field optional, omitted = "leave unchanged"
// Max lengths (HTTP 422 if exceeded): business_name / category / brand_tone / sign_off / escalation_contact 255;
// language 16; each forbidden_topics / preferred_phrases ELEMENT 255; description / brand_instructions unlimited.
interface GmbBusinessContextUpsertRequest {
  business_name?: string | null;
  category?: string | null;
  description?: string | null;
  brand_tone?: string | null;
  language?: string | null;   // null resets to "en" (never stored as null)
  brand_instructions?: string | null;
  forbidden_topics?: string[] | null;
  preferred_phrases?: string[] | null;
  sign_off?: string | null;
  escalation_contact?: string | null;
}

// ---- Automation settings ----
type AutomationStatus = "AUTOMATION_ENABLED" | "AUTOMATION_DISABLED";

interface GmbAutomationSettings {
  gmb_location_id: string;
  status: AutomationStatus;
  auto_reply_min_rating: number;
  auto_reply_max_rating: number;
}

// Full-replace write — every field has a server default
interface GmbAutomationSettingsUpdateRequest {
  status?: AutomationStatus;             // default AUTOMATION_ENABLED
  auto_reply_min_rating?: number;        // default 3
  auto_reply_max_rating?: number;        // default 5
}

// ---- Reviews ----
interface GmbReviewMediaItem {
  type: "IMAGE" | "VIDEO";           // "VIDEO" iff video_url is present
  thumbnail_url: string;             // the photo, or a video's poster frame — Google-hosted, not permanent
  video_url: string | null;          // playable URL; null for IMAGE
  label: string | null;              // reviewer's caption (≤255 chars)
}

interface GmbReview {
  id: string;
  gmb_location_id: string;
  google_review_id: string;
  reviewer_display_name: string | null;
  reviewer_profile_photo_url: string | null;  // null when anonymous / none supplied
  reviewer_anonymous: boolean | null;
  star_rating: number | null;
  comment: string | null;
  google_create_time: string;
  google_update_time: string;
  google_reply_comment: string | null;
  google_reply_state: string | null;   // Google's own open enum
  google_review_reply_url: string | null;
  media: GmbReviewMediaItem[];          // never null; [] when the review has no media
  reply_state: string;                  // Sendlo lifecycle marker; currently always "DISCOVERED"
  last_synced_at: string;
}

// ---- Review reply workflow ----
type ReplyWorkflowStatus =
  | "GENERATED" | "EDITED" | "APPROVED" | "PUBLISHED" | "PUBLISH_FAILED" | "CONFLICT";

interface GmbReply {
  attempt: number;
  reply_text: string | null;      // current effective draft
  char_count: number | null;
  provider: string | null;
  model: string | null;
  created_at: string;
  workflow_status: ReplyWorkflowStatus | null;
  edited_at: string | null;
  approved_text: string | null;   // frozen at last approval
  approved_at: string | null;
  published_at: string | null;
  publish_error: string | null;
}

interface GmbReplyStatus {
  status: "ready" | "none" | "failed";
  reply: GmbReply | null;
}

interface GmbReplyEditRequest {
  reply_text: string; // required, min 1 char
}

// ---- Local Posts ----
type GmbPostType = "UPDATE" | "OFFER" | "EVENT";
type PostWorkflowStatus =
  | "GENERATED" | "EDITED" | "APPROVED" | "PUBLISHED" | "PUBLISH_FAILED" | "PUBLISH_UNKNOWN";
type GmbPostCtaActionType = "BOOK" | "ORDER" | "SHOP" | "LEARN_MORE" | "SIGN_UP" | "CALL";

interface GmbPost {
  id: string;
  gmb_location_id: string;
  post_type: GmbPostType;
  title: string | null;      // original AI output, never mutated
  body: string | null;
  cta_text: string | null;
  provider: string | null;
  model: string | null;
  created_at: string;
  workflow_status: PostWorkflowStatus | null;
  edited_title: string | null;
  edited_body: string | null;
  edited_cta_text: string | null;
  edited_at: string | null;
  approved_title: string | null;
  approved_body: string | null;   // the only field actually sent to Google
  approved_cta_text: string | null;
  approved_at: string | null;
  published_at: string | null;
  publish_error: string | null;
  edited_cta_action_type: GmbPostCtaActionType | null;
  edited_cta_url: string | null;
  approved_cta_action_type: GmbPostCtaActionType | null;
  approved_cta_url: string | null;
  // google_post_resource_id is deliberately NOT part of the API response
}

interface GmbPostGenerateRequest {
  post_type: GmbPostType;
  topic?: string | null;
  details?: string | null;
  cta_text?: string | null;
  offer_details?: string | null;   // required (non-empty) if post_type === "OFFER"
  event_details?: string | null;   // required (non-empty) if post_type === "EVENT"
}

// FULL REPLACEMENT on every call — see §11
interface GmbPostEditRequest {
  title?: string | null;
  body: string;                          // required, min 10 chars
  cta_text?: string | null;
  cta_action_type?: GmbPostCtaActionType | null;
  cta_url?: string | null;               // required iff cta_action_type set and not CALL
}
```

---

## 19. Frontend state-management guidance

This repository has no existing frontend code (see §23) — the following is implementation-agnostic guidance, not a mandate for a specific library.

Logical client state a GMB module needs to track:
- **Selected Google account** (`GmbAccount.id`) — drives which locations are discoverable.
- **Selected location** (`GmbLocation.id`) — drives every downstream reviews/posts/context/automation call; re-fetch this record after enable/disable/discovery so `profile_sync_status`/`review_sync_status` stay current.
- **Reviews collection** — paginated list, each row now carrying a `reply` summary (`workflow_status`/`origin`/`approved_by`/`published_text`/`published_at`/`publish_error`/`hold_reason`, or `null`) as of GMB-9H — see §27.6 — so the list itself no longer needs an N+1 fetch to show per-row Sendlo reply/automation state. `GET /gmb/reviews/{id}/reply` (`GmbReplyStatus`) is still the source for a review's full detail (reply text, attempt number, provider/model, timestamps) when the owner actually opens one.
- **Posts collection** — paginated list of `GmbPost`, each already carrying its own full workflow state inline (no separate fetch needed, unlike reviews/replies).
- **Current reply-in-progress / post-in-progress editor state** — local form state seeded from the server response's `edited_*` (or original) fields; see §11 for why this must always represent the *complete* editable state, not a diff.
- **Loading states** — separate flags per mutating action (generate/edit/approve/publish) so, e.g., a slow AI generation call doesn't disable the unrelated "edit" button for a *different* review already on screen.
- **Mutation states / optimistic UI**: given the strict state-machine and rate limits, prefer **pessimistic** updates (wait for the server response, then update local state from it) over optimistic UI for every workflow transition — especially publish, where the server is the sole source of truth for whether the operation actually reached Google.
- **Errors**: keep the last error per-resource-per-action (not a single global error banner) so a failed publish on post A doesn't obscure an unrelated successful edit on post B.

---

## 20. Integration examples

All examples omit the `/api/v1` prefix per §2's convention; add it for the real request. All success examples show `200` with the envelope's `data` field only (omitting the constant `success`/`errors`/`metadata` wrapper for brevity except where `metadata` matters).

**1. Connect Google**
```
POST /gmb/oauth/connect
Authorization: Bearer <token>
{ "platform": "web" }

→ 200 { "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?..." }
```

**2. List accounts**
```
GET /gmb/accounts
Authorization: Bearer <token>

→ 200 [ { "id": "...", "google_user_id": "...", "email": "owner@business.com",
          "connected": true, "token_expires_at": "2026-09-20T15:00:00+00:00",
          "created_at": "2026-09-01T10:00:00+00:00" } ]
```

**3. Discover locations**
```
GET /gmb/accounts/{account_id}/locations
Authorization: Bearer <token>

→ 200 [ { "id": "...", "gmb_account_id": "...", "google_location_resource": "accounts/123/locations/456",
          "display_name": "Acme Coffee", "address": "1 Main St, Springfield",
          "is_verified": true, "enabled": false, "last_synced_at": "...", "created_at": "...",
          "phone_number": null, "website_uri": null, "primary_category_name": null,
          "regular_hours": null, "business_status": null, "place_id": null,
          "last_profile_synced_at": null, "profile_sync_status": "PENDING", "profile_sync_error": null,
          "review_sync_status": "PENDING", "last_review_sync_at": null,
          "next_review_sync_at": null, "last_review_sync_error": null } ]
```

**4. Enable location**
```
POST /gmb/locations/{location_id}/enable
Authorization: Bearer <token>

→ 200 { "id": "...", ..., "enabled": true, "profile_sync_status": "OK",
        "phone_number": "+1-555-0100", "business_status": "OPEN", ... }
```

**5. List reviews**
```
GET /gmb/locations/{location_id}/reviews?page=1&page_size=20
Authorization: Bearer <token>

→ 200 data: [ { "id": "...", "google_review_id": "...", "star_rating": 5,
                "comment": "Great service!", "reviewer_display_name": "Jane D.",
                "reviewer_profile_photo_url": "https://lh3.googleusercontent.com/a/...",
                "media": [
                  { "type": "IMAGE", "thumbnail_url": "https://lh3.googleusercontent.com/p/...",
                    "video_url": null, "label": "The dessert" },
                  { "type": "VIDEO", "thumbnail_url": "https://lh3.googleusercontent.com/p/...",
                    "video_url": "https://video.googleusercontent.com/v/...", "label": null }
                ],
                "google_reply_comment": null, "reply_state": "DISCOVERED", ... } ]
      metadata: { "page": 1, "page_size": 20, "total": 3 }
```

**6. Generate reply**
```
POST /gmb/reviews/{review_id}/reply
Authorization: Bearer <token>

→ 200 { "status": "ready",
        "reply": { "attempt": 1, "reply_text": "Thank you so much, Jane! ...",
                   "char_count": 87, "provider": "template", "model": null,
                   "created_at": "...", "workflow_status": "GENERATED",
                   "edited_at": null, "approved_text": null, "approved_at": null,
                   "published_at": null, "publish_error": null } }
```

**7. Edit reply**
```
PUT /gmb/reviews/{review_id}/reply
Authorization: Bearer <token>
{ "reply_text": "Thanks so much, Jane! We loved having you." }

→ 200 { "status": "ready", "reply": { ..., "workflow_status": "EDITED", "edited_at": "..." } }
```

**8. Approve reply**
```
POST /gmb/reviews/{review_id}/reply/approve
Authorization: Bearer <token>
(no body)

→ 200 { "status": "ready", "reply": { ..., "workflow_status": "APPROVED",
        "approved_text": "Thanks so much, Jane! We loved having you.", "approved_at": "..." } }
```

**9. Publish reply**
```
POST /gmb/reviews/{review_id}/reply/publish
Authorization: Bearer <token>
(no body)

→ 200 { "status": "ready", "reply": { ..., "workflow_status": "PUBLISHED",
        "published_at": "...", "publish_error": null } }
```

**10. Generate UPDATE post**
```
POST /gmb/locations/{location_id}/posts/generate
Authorization: Bearer <token>
{ "post_type": "UPDATE", "topic": "New autumn menu", "cta_text": "Try it today" }

→ 200 { "id": "...", "post_type": "UPDATE", "title": null,
        "body": "Our new autumn menu just dropped! ...", "cta_text": "Try it today",
        "workflow_status": "GENERATED", "edited_title": null, "edited_body": null,
        "edited_cta_action_type": null, "edited_cta_url": null,
        "approved_cta_action_type": null, "approved_cta_url": null, ... }
```

**11. Edit UPDATE post (no CTA)**
```
PUT /gmb/posts/{post_id}
Authorization: Bearer <token>
{ "title": null, "body": "Our new autumn menu is here — pumpkin spice everything!",
  "cta_text": "Try it today", "cta_action_type": null, "cta_url": null }

→ 200 { ..., "workflow_status": "EDITED", "edited_body": "Our new autumn menu is here...",
        "edited_cta_action_type": null, "edited_cta_url": null }
```

**12. Edit UPDATE post with structured CTA**
```
PUT /gmb/posts/{post_id}
Authorization: Bearer <token>
{ "title": null, "body": "Our new autumn menu is here!",
  "cta_text": "Order now", "cta_action_type": "ORDER", "cta_url": "https://acme.example/order" }

→ 200 { ..., "edited_cta_action_type": "ORDER", "edited_cta_url": "https://acme.example/order" }
```

**13. Approve post**
```
POST /gmb/posts/{post_id}/approve
Authorization: Bearer <token>
(no body)

→ 200 { ..., "workflow_status": "APPROVED",
        "approved_body": "Our new autumn menu is here!",
        "approved_cta_action_type": "ORDER", "approved_cta_url": "https://acme.example/order",
        "approved_at": "..." }
```

**14. Publish post**
```
POST /gmb/posts/{post_id}/publish
Authorization: Bearer <token>
(no body)

→ 200 { ..., "workflow_status": "PUBLISHED", "published_at": "...", "publish_error": null }
```

**15. PUBLISH_FAILED example**
```
POST /gmb/posts/{post_id}/publish   (Google rejected the request, e.g. policy violation)

→ 502 {
  "success": false,
  "message": "Publishing the post failed: Google did not confirm the post as submitted (state='REJECTED')",
  "data": null,
  "errors": [{ "code": "EXTERNAL_SERVICE_ERROR", "message": "Publishing the post failed: ..." }]
}
// A subsequent GET /gmb/posts/{post_id} shows workflow_status: "PUBLISH_FAILED", publish_error set.
// Retry via POST .../publish again is safe.
```

**16. PUBLISH_UNKNOWN example**
```
POST /gmb/posts/{post_id}/publish   (network failure mid-create, no resource id obtained)

→ 502 {
  "success": false,
  "message": "Publishing the post failed: Publish outcome could not be confirmed after a network failure; a post may have been created — verify directly on Google Business Profile before editing and republishing",
  "errors": [{ "code": "EXTERNAL_SERVICE_ERROR", "message": "..." }]
}
// GET /gmb/posts/{post_id} → workflow_status: "PUBLISH_UNKNOWN".
// A subsequent POST .../publish → 409 CONFLICT, blocked. Only PUT .../posts/{id} (edit) can proceed.
```

**17. Clear a previously-set CTA**
```
PUT /gmb/posts/{post_id}
Authorization: Bearer <token>
{ "title": "...", "body": "...", "cta_text": "...", "cta_action_type": null, "cta_url": null }

→ 200 { ..., "edited_cta_action_type": null, "edited_cta_url": null }
// The previously-set structured CTA is gone — this is the correct, intended way to clear it,
// and is also what happens ACCIDENTALLY if a client omits these fields from any PUT (see §11).
```

---

## 21. Frontend page / component mapping

Integration map only — not a UI design spec.

| Backend capability | Likely frontend area |
|---|---|
| §3 OAuth connect/callback | GMB connection/onboarding flow (entry point before any location exists) |
| `GET /gmb/accounts`, disconnect | Account management (settings) |
| `GET .../locations`, enable/disable | Account/location picker (post-connect step) |
| `GmbLocationResponse` fields | Location dashboard (profile summary, sync status indicators) |
| Business context GET/PUT | Business context admin form |
| Automation settings GET/PUT | Automation settings panel (per-location) |
| Reviews list/detail | Reviews inbox |
| Reply generate/edit/approve | Reply editor (per-review, likely inline/expand-in-list) |
| Reply publish + state display | Reply approval/publishing action bar + status badge |
| Posts generate | Local Posts creation flow |
| Posts list/detail | Local Posts list/detail view |
| Post edit + CTA fields | Post editor with a dedicated CTA sub-editor (action type selector + conditional URL field, per §10) |
| Post approve | Approval state / confirmation step |
| Post publish + state display | Publish result / status badge (with the `PUBLISH_UNKNOWN` warning treatment from §8) |

---

## 22. Testing contract for frontend

Minimum test coverage per critical state, with a suggested MSW-mock vs. real-backend split:

| Case | MSW (mocked) | Integration (real backend) |
|---|---|---|
| OAuth success/failure redirect handling | ✅ (mock the `?gmb=&reason=` landing states) | Optional smoke test only (real Google consent can't be automated easily) |
| Location enable/disable | ✅ | ✅ |
| Review list load + pagination | ✅ | ✅ |
| Reply generation (idempotent re-call) | ✅ | ✅ |
| Reply edit | ✅ | ✅ |
| Reply approval | ✅ | ✅ |
| Reply publish success | ✅ | ✅ (against a template/stub AI + fake Google client environment, never live Google) |
| Reply publish → CONFLICT | ✅ | ✅ |
| Post generation (all 3 types) | ✅ | ✅ |
| Post edit (full-replace, including the CTA-clearing footgun from §11) | ✅ — this is the highest-value test to write, since it's the easiest correctness bug to introduce | ✅ |
| CTA validation (all 6 action types + the CALL-no-url rule + missing-URL rejection) | ✅ | Optional — validation is deterministic and doesn't need a live backend |
| Post approval | ✅ | ✅ |
| Post publish success (UPDATE only) | ✅ | ✅ |
| Post publish failure (OFFER/EVENT rejection, and a definitive Google rejection) | ✅ | ✅ |
| `PUBLISH_UNKNOWN` lockout (publish blocked, only edit allowed) | ✅ | ✅ — this is a correctness-critical invariant, worth a real-backend regression test |
| Legacy post with no structured CTA (both `edited_cta_*`/`approved_cta_*` null) | ✅ | — |
| Expired Google content (location with nulled profile fields, deleted review → 404) | ✅ | Harder to set up against a real backend (requires waiting out or manipulating retention) — prefer MSW |
| `401` | ✅ | ✅ (token-expiry smoke test) |
| `403` (`USAGE_LIMIT_EXCEEDED`, platform-wide) | ✅ | — (no current GMB route triggers it) |
| `404` (including the "belongs to another user" case) | ✅ | ✅ |
| `409` (all four sources: concurrent-op lock, wrong-state action, reply CONFLICT, PUBLISH_UNKNOWN block) | ✅ | ✅ |
| `422` (both error shapes from §6) | ✅ | ✅ |
| `429` (per-minute limit AND the separate reply-attempt cap) | ✅ | Optional — real rate-limit testing is flaky in CI |
| Network failure / `5xx` | ✅ | — |

---

## 23. Backend gaps relevant to frontend

Verified against the actual repository, not the original plan:

- **No frontend code exists in this repository** — this document is the starting point, not a description of an existing implementation.
- ~~**No `PATCH` or `DELETE` verb anywhere in this API.**~~ *(superseded — see §4's verification note; GMB-12H-1 adds `DELETE /gmb/posts/{id}/google`)* Every mutation is `PUT` (full-replace, except business context) or `POST` (an action, or full-replace-by-convention for automation settings).
- **`OFFER`/`EVENT` Local Post publishing is unsupported** — generation/edit/approval work for all three types, but only `UPDATE` can actually publish (§9).
- **Google-side Local Post editing is an explicit, separate action (GMB-12H-1)** — the ordinary `PUT /gmb/posts/{id}` edit is unchanged: after publish it still starts a new version that publishes as a brand-new Google post. Changing the live post in place is only `POST /gmb/posts/{id}/google-update`, and removing it is only `DELETE /gmb/posts/{id}/google` (§27.17). Both are available only while the post's Google link exists (≤ 30 days after publishing — the Google-Content retention cap) and never change media.
- **`PUBLISH_UNKNOWN` requires manual recovery** — there is no automated reconciliation path; the owner must check Google Business Profile directly and then explicitly edit (§8). This is a locked, accepted product risk (a possible orphaned Google post), not a bug to work around client-side.
- **No admin analytics endpoints** exist in gmb-service itself.
- **`created_by_admin_id` on business context is always `null`** in the current phase — admin-service integration for this specific field does not exist yet (the route hardcodes `admin_id=None`); do not build UI that expects this to ever be populated until a backend phase adds it.
- **No `Retry-After` header/field on `429` responses** — frontend cannot algorithmically determine a safe retry delay from the response; use a fixed client-side backoff instead.
- **`GET /gmb/locations/{id}/reviews` does not embed reply-workflow data** — reply state is a separate resource fetched per-review via `GET /gmb/reviews/{id}/reply`; there is no bulk/batch endpoint to fetch many reviews' reply states in one call.
- **No webhook/real-time push for review sync completion, reply publish completion, or post publish completion** — `POST /gmb/locations/{id}/sync` only *queues* a sync (§4); the frontend must poll (re-`GET`) to observe results, there is no push notification for any of these async-adjacent operations within gmb-service itself.
- **CORS origins are environment-configured, not visible in this audit** — confirm `CORS_ORIGINS` is set correctly in each deployed environment before assuming direct browser calls will succeed (§2).
- **No conflict between this document and current code was found during this audit** — all discrepancies noted above are gaps/limitations, not documentation-vs-code contradictions; the task brief's own "known endpoint surface" list was the only pre-existing document checked against code, and it undercounted by exactly one endpoint (`POST /gmb/reviews/{review_id}/reply/regenerate`, corrected in §4).

**Frontend must never compensate for any of the above with unsafe client-side behavior** — in particular, never simulate `PATCH` semantics by fetching-then-re-PUTting a merged object behind the scenes without the user's current full intended state (§11), and never build an automated recovery/retry path for `PUBLISH_UNKNOWN`.

---

## 24. Frontend Integration Freeze

**GMB backend is frozen at commit `7b811c82955c87448f99c353b9f9b37fc78fee65`.**

Frontend development may proceed against this contract as written. Any change to GMB backend behavior — a new endpoint, a changed field, a changed status code, a changed state-machine transition — must be treated as a new, explicitly approved backend phase (e.g. "GMB-9"), and this document must be updated as part of that phase before frontend code is expected to adapt to it. The backend must never change API behavior silently while frontend development is in progress against this contract.

---

## 25. Frontend implementation sequence

Based only on current backend readiness (§4–§17) — no phase below requires backend work.

**Phase 1 — Foundation**
- Shared API client (base URL, `Authorization` header injection, envelope unwrapping, typed error handling per §6/§16)
- Auth integration (reuse existing Sendlo JWT/refresh flow — no GMB-specific auth work)
- OAuth connect/callback landing page (§3)
- Account list + disconnect
- Location discovery + enable/disable + location dashboard shell

**Phase 2 — Reviews & reply workflow**
- Reviews list (paginated) + detail
- Reply generation, edit, approve UI (state machine per §7)
- Reply publish + `CONFLICT` handling (§14) — build the conflict UX deliberately, don't defer it
- Manual sync trigger + `review_sync_status`/`profile_sync_status` display

**Phase 3 — Local Posts**
- Post generation (all 3 types, with the `offer_details`/`event_details` required-field UX for OFFER/EVENT)
- Post editor implementing full-replace correctly from day one (§11) — this is the highest-risk area for a subtle data-loss bug, prioritize a solid editor component + test coverage here
- CTA sub-editor (§10) with the exact per-action-type URL rule enforced client-side (as a UX nicety; the backend is authoritative regardless)
- Approval UI
- Publish UI, including the `PUBLISH_UNKNOWN` lockout treatment (§8) and the `OFFER`/`EVENT` publish-button suppression (§9)

**Phase 4 — Error handling, retention, edge cases, integration tests**
- Full §16 error/empty-state matrix
- Retention-aware rendering (§15): nulled profile fields, expired review 404s
- Rate-limit UX (§17): button disabling, no auto-retry loops
- Business context + automation settings admin forms
- Full test suite per §22

---

## 26. Explicit backend non-goals

Frontend development must **not** assume support for, or build UI that implies:

- `OFFER` or `EVENT` Local Post publishing
- Post/reply scheduling (publish-at-a-future-time)
- Recurring posts
- Bulk publishing (multiple reviews/posts in one call)
- `PATCH` (partial post/reply edits) — every edit is full-replace (§11), except business context's `PUT` (§5)
- `DELETE` of any GMB resource
- Analytics/reporting endpoints
- Google profile write-back (this API only ever *reads* Google's profile; it never edits business hours, description, etc. on Google)
- Automatic `PUBLISH_UNKNOWN` recovery/reconciliation
- A bulk/list-many "list_local_posts across locations" endpoint (posts are listed per-location only)
- Content-based matching/reconciliation of any kind (explicitly forbidden by the backend's own design — see §8/§13)
- Any new backend automation architecture beyond the locked GMB-1..GMB-8 scope described in this document

If a product requirement needs any of the above, it requires a new backend phase and an updated version of this document — never a frontend-only workaround.

---

## 27. GMB-9G frontend integration update (review media, provenance, explicit automation consent)

This section documents what changed since §1-26's `7b811c8` baseline, and how the Sendlo owner console (`products/Sendlo`) integrates it. It is additive documentation only — nothing in §1-26 was invalidated; read this section as a diff on top of them, not a replacement.

### 27.1 New/changed response fields

**`GmbReviewResponse` (`GET /gmb/locations/{id}/reviews`, `GET /gmb/reviews/{id}`) — GMB-9A:**

```jsonc
{
  // ...every field already documented in §6, plus:
  "reviewer_profile_photo_url": "https://lh3.googleusercontent.com/...",  // null for an anonymous reviewer, or when Google supplied none
  "media": [
    { "type": "IMAGE", "thumbnail_url": "https://...", "video_url": null, "label": null },
    { "type": "VIDEO", "thumbnail_url": "https://...", "video_url": "https://...", "label": null }
  ]  // always an array; [] when the review has no attached media
}
```

`media`/`reviewer_profile_photo_url` are Google-hosted URLs of **undocumented lifetime** — the frontend must render a load-failure fallback (never a broken image) and must never download, cache, or re-host them. Both are Content: they disappear (the whole review row is deleted) at the review's existing retention boundary — no separate retention clock.

**`GmbReplyResponse` (every `/gmb/reviews/{id}/reply*` endpoint) — GMB-9C:**

```jsonc
{
  // ...every field already documented in §6/§7, plus:
  "origin": "OWNER",           // "OWNER" | "AUTOMATION" | null — who/what created this attempt, set once, never changes
  "approved_by": null,         // "OWNER" | "AUTOMATION_RULE" | null — null means never approved
  "published_text": null       // exact text of this attempt's own last CONFIRMED publish, or null; survives a later edit/re-approve untouched until the NEXT confirmed publish
}
```

Manual/owner replies always have `origin: "OWNER"`. `origin: "AUTOMATION"` only appears on a review the automation worker (GMB-9F) generated. The existing `approved_text`/`published_at` semantics (§7/§13) are unchanged; `published_text` is a NEW, separate field — it is what makes the existing owner-replace flow (edit → re-approve → publish over an already-`PUBLISHED` reply) work without a false `CONFLICT` (see §13's reconciliation rule, unchanged: Google's current comment equal to `approved_text` → idempotent success; equal to `published_text` but not `approved_text` → this attempt's own prior publication, safe to overwrite; anything else non-empty → `CONFLICT`).

**`AutomationSettingsResponse` (`GET`/`PUT` `/gmb/locations/{id}/automation`) — GMB-9D:**

```jsonc
{
  "gmb_location_id": "...",
  "status": "AUTOMATION_ENABLED",         // unchanged — the legacy kill switch, §5/§6
  "auto_reply_min_rating": 3,              // unchanged — display-only range, no automation meaning
  "auto_reply_max_rating": 5,
  "reply_mode": "APPROVAL_REQUIRED",       // NEW — "DISABLED" | "APPROVAL_REQUIRED" | "AUTO_4_5"
  "automation_consent": null                // NEW — null, or the object below
}
```

`reply_mode` is entirely separate from `status` — both exist, both are real, neither implies the other. `PUT /gmb/locations/{id}/automation`'s request body is **unchanged** and still has no `reply_mode` key; the endpoint rejects one with a 422 (`extra: "forbid"`, same mechanism as every other unknown field on this request). `reply_mode` can only become `"AUTO_4_5"` through §27.2's dedicated consent endpoint.

### 27.2 New endpoints — explicit automation consent (GMB-9D)

```
POST /gmb/locations/{id}/automation/consent          — grant
POST /gmb/locations/{id}/automation/consent/revoke    — revoke
```

Same auth/envelope/rate-limit conventions as every other endpoint in this document (§3/§2/§17; both are rate-limited 20/60s per scope, matching `enable`/`disable`'s pattern). Both return the **same shape** as `GET /gmb/locations/{id}/automation` (§27.1).

**Grant** — request body:

```jsonc
{ "consent_text_version": "gmb-reply-automation-consent-2026-09-21-v1" }
```

`consent_text_version` is required and must match the backend's current constant **exactly**, or the request is rejected (422). A duplicate grant while one is already active is rejected with `409 CONFLICT`. Success sets `reply_mode: "AUTO_4_5"` and populates `automation_consent`:

```jsonc
{
  "granted_at": "2026-09-21T10:00:00+00:00",
  "granted_by_user_id": "...",
  "effective_from": "2026-09-21T10:00:00+00:00",
  "revoked_at": null,
  "consent_text_version": "gmb-reply-automation-consent-2026-09-21-v1"
}
```

**Revoke** — no request body. 404s if no consent is currently active. Success sets `reply_mode` back to `"APPROVAL_REQUIRED"` and sets `automation_consent.revoked_at`.

> **RESOLVED by GMB-9H** (backend-only; frontend not yet updated to use it — see §27.6): there is now an endpoint field that returns the currently-required `consent_text_version` (`AutomationSettingsResponse.current_consent_text_version`, on `GET /gmb/locations/{id}/automation`), so a frontend no longer has to hand-sync a literal copy of the backend's constant. `src/lib/gmbConsent.ts::GMB_CONSENT_TEXT_VERSION` in `products/Sendlo` still hand-syncs it as of this writing — that is a **frontend integration gap**, not a backend one, until GMB-9I or later picks it up.
>
> **RESOLVED by GMB-9H** (backend-only; frontend not yet updated to use it — see §27.6): the review list (`GET /gmb/locations/{id}/reviews`) now embeds each review's current reply-workflow state (`reply.workflow_status`/`origin`/`approved_by`/`published_text`/`published_at`/`publish_error`/`hold_reason`, or `null`) via ONE batched query for the whole page — never one query per review. The frontend review list has not yet been updated to read this field; it still shows only what §6's baseline response contained (Google's own reply presence via `google_reply_comment`) plus a per-review detail fetch on expand.
>
> **RESOLVED by GMB-9H** (backend-only; frontend not yet updated to use it — see §27.6): `GmbReplyResponse` now includes `hold_reason` (why an automated attempt didn't auto-publish — e.g. consent revoked, rating changed, Google reply already exists — or `null`). The frontend has no `hold_reason` display yet (`src/types/gmb.ts` predates this field) — a frontend phase can now add one.

### 27.3 1-3★ vs. 4-5★ vs. rating-only automation behavior (GMB-9F, as presented to the owner)

The frontend never decides eligibility — it only presents `reply_mode`/`automation_consent` and explains, in `src/components/gmb/automation-status.tsx`, what an active `AUTO_4_5` + consent combination means:

- **4-5★ reviews** (with or without written text) may be automatically generated, validated and published — no owner review step, no grace period once validation passes.
- **Rating-only 4-5★ reviews** (a star rating with no comment) are equally eligible — the AI never invents review content to fill the gap.
- **1-3★ reviews** are never auto-published, regardless of `reply_mode`/consent — automation may still prepare a suggested draft, which is left exactly like an ordinary owner-generated draft (`GENERATED`, `origin: "AUTOMATION"`) awaiting the owner's own `approve()`/`publish()` through the existing manual workflow (§7/§12/§13, unchanged).
- **GMB-9K: a review Google already has a reply on is skipped entirely, for BOTH bands above** — if the review's synced state already shows a Google reply *before* automation ever looks at it, nothing is generated, nothing is validated, nothing is approved, and no attempt row is created at all (not even a held one) — the review simply never becomes a candidate. This is a **different situation** from the pre-existing `GOOGLE_REPLY_EXISTS` conflict (§27.2/§27.6, still unchanged): that one is the live, last-moment safety check that catches a *foreign reply appearing after* automation has already started working on a review (a genuine race — the DB-synced signal this bullet describes cannot see that case, by design), and it still produces a normal, owner-visible `CONFLICT` attempt exactly as before. A review skipped under this bullet never produces an attempt at all, so there is nothing new for the frontend to render for it — it looks identical to a review automation simply hasn't reached yet.

### 27.4 Frontend routes actually used

The console does **not** use per-resource static routes for the GMB module — everything is one query-param-driven workspace page:

```
/gmb?account=<id>&section=locations|reviews|posts&location=<id>&review=<id>&post=<id>
/gmb/callback?gmb=connected|failed&reason=...   — public, OAuth browser-redirect target (§3)
```

`section` selects the tab; `location`/`review`/`post` drill into the workspace without a page navigation. Automation status/consent lives inside the `locations` section's location-detail drill-down (`AutomationStatus`, rendered alongside the existing `AutomationForm`), not a separate route.

### 27.5 Frontend implementation inventory (for reference, not a new contract)

- `src/types/gmb.ts` — `GmbReviewMediaItem`, `reviewer_profile_photo_url`/`media` on `GmbReview`; `origin`/`approved_by`/`published_text` on `GmbReply`; `GmbReplyMode`, `GmbAutomationConsent`, `reply_mode`/`automation_consent` on `GmbAutomationSettings`; `GrantAutomationConsentInput`.
- `src/api/gmb.ts` — `grantAutomationConsent`, `revokeAutomationConsent`.
- `src/hooks/gmb/useGmbAutomation.ts` — `useGrantGmbConsent`, `useRevokeGmbConsent`.
- `src/lib/gmbConsent.ts` — the consent text/version constant (see the gap noted in §27.2) and reply-mode copy helpers.
- `src/components/gmb/automation-status.tsx` — the automation status + consent grant/revoke UI (§27.3).
- `src/components/gmb/reviewer-avatar.tsx`, `src/components/gmb/review-media.tsx` — reviewer photo and review media rendering, both with load-failure fallbacks.
- `src/components/gmb/reply-workflow-panel.tsx`, `src/components/gmb/review-detail.tsx` — extended (not replaced) to show provenance and media alongside the existing, unchanged manual reply workflow.

### 27.6 GMB-9H — backend contract gap closure (backend-only; not yet integrated into the frontend)

This closes 3 of the 4 gaps a forensic audit confirmed after GMB-9G (a 4th, `revoked_by_user_id`, was never documented as a frontend-facing gap in this file but is included below for completeness). **Purely additive** — every field below is new; nothing existing changed meaning, and no endpoint path, status code, or existing field changed. `products/Sendlo` has not been updated to read any of these fields yet.

**`AutomationSettingsResponse` (`GET`/`PUT` `/gmb/locations/{id}/automation`, and both consent endpoints in §27.2) — NEW field:**

```jsonc
{
  // ...every field already documented in §27.1, plus:
  "current_consent_text_version": "gmb-reply-automation-consent-2026-09-21-v1"  // NEW — the LIVE value a grant must match right now; always present, even before any consent has ever been granted for this location
}
```

Not the same thing as `automation_consent.consent_text_version` (§27.2) — that field is a **frozen, historical** record of whatever version a *specific* grant acknowledged at the time it was made, and never changes afterward even if the backend later bumps the live constant. `current_consent_text_version` is always the live value, on every response, for every location. A frontend can now read this instead of hand-syncing a literal copy of the backend's constant (see §27.2's now-resolved gap note).

**`AutomationConsentResponse` (the `automation_consent` object, §27.2) — NEW field:**

```jsonc
{
  // ...every field already documented in §27.2, plus:
  "revoked_by_user_id": null  // NEW — UUID string once revoked (always equal to the same user who owns the location — this backend has no multi-user collaboration model), null while active/never-revoked
}
```

**`GmbReplyResponse` (every `/gmb/reviews/{id}/reply*` endpoint, and now also nested inside each review-list row — see below) — NEW field:**

```jsonc
{
  // ...every field already documented in §6/§7/§27.1, plus:
  "hold_reason": null  // NEW — a set of sanitized strings (e.g. "CONSENT_REVOKED", "RATING_CHANGED", "REVIEW_EXPIRED", "GOOGLE_REPLY_EXISTS", "VALIDATION_FAILED", "PUBLISH_FAILED", and — additive, see below — "GOOGLE_REVIEW_READ_NOT_FOUND", "GOOGLE_REVIEW_REPLY_NOT_FOUND", "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_1", "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_2", "GOOGLE_REVIEW_NOT_FOUND_PERSISTENT", "GOOGLE_REPLY_REJECTED") or null. New values are added over time: treat an unrecognised value as a generic "on hold" state, never crash on it.
}
```

`hold_reason` is `null` for every manually-created (`origin: "OWNER"`) reply and for a successfully `PUBLISHED` automation reply. It is **never** set for a pre-generation hold the automation worker can return before any attempt row even exists (e.g. consent revoked or the rating changed before generation started) — those are worker-log-only and have no database row to persist onto; this field only ever reflects a value actually written to an existing attempt row. Not a raw exception, stack trace, or internal diagnostic — see `GmbReplyGenerationAttempt.hold_reason`'s own docstring in the backend source for the exhaustive value list and exactly when each is written.

**Review-resource 404 — new `hold_reason` values and `error_code` (additive; no existing field, status code or enum value changed).** Google's `reviews.get` / `reviews.updateReply` sometimes answers `404 Requested entity was not found` for a review that its own review list still returns. A 404 is **not** proof the review was deleted: Sendlo never deletes or hides the review because of it, and never regenerates the AI reply because of it. The reply stays `workflow_status: "PUBLISH_FAILED"` (unchanged) with the same approved text, and `hold_reason` says why:

| `hold_reason` | Meaning | Owner action |
|---|---|---|
| `GOOGLE_REVIEW_READ_NOT_FOUND` | Google 404'd the read Sendlo does just before publishing | "Retry publish" is still safe and still offered |
| `GOOGLE_REVIEW_REPLY_NOT_FOUND` | The read succeeded but Google 404'd the reply write — and so did Sendlo's one immediate retry (after a ~3 s pause it re-reads the review and re-sends the *same* text, or marks it published if Google already shows it). Sendlo has also asked for a fresh review sync and will re-try when that returns the review | Same |
| `GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_1` / `_RETRY_2` | *(automation attempts only)* the first / second automatic re-try of that write also failed with a 404 (on the read or the write). Still recoverable: each further re-try waits for a later review sync | Same |
| `GOOGLE_REPLY_REJECTED` | Google reports the approved reply as `REJECTED` / policy-violating (the reply that landed despite a 404, or the retried write's response). The same text would be rejected again, so nothing is retried or regenerated automatically | Edit the reply, approve, and publish again |
| `GOOGLE_REVIEW_NOT_FOUND_PERSISTENT` | *(automation attempts only)* automation's bounded re-tries are used up (one for a read 404; three for a reply-write 404) and Google still 404'd. A manual "Retry publish" never causes this value and never counts as automation's re-try | Only a manual "Retry publish" acts on it now |

These are also written on **owner** attempts (`origin: "OWNER"`) so the owner sees why a manual publish failed — the earlier statement that `hold_reason` is always `null` for `origin: "OWNER"` now has this one exception. The value is cleared (`null`) once the reply is `PUBLISHED`.

A publish that hits a reply-write 404 may take a few seconds longer than usual (the one immediate retry above). `POST /gmb/reviews/{id}/reply/publish` on such a 404 returns **`502`** (same status and envelope as any failed publish) but with `errors[0].code = "GOOGLE_REVIEW_NOT_FOUND"` instead of `"EXTERNAL_SERVICE_ERROR"`, and a message that names the operation without any URL or ids. A client that switches on `errors[0].code` should treat the new code like any other failed publish (show `publish_error`, offer Retry). Automation never retries this on a schedule: it re-publishes the *same* approved text a small, fixed number of times (once after a read 404; up to three times after a reply-write 404), each time only after a later successful review sync returned the review, and never regenerates the reply.

**`GmbReviewResponse` (`GET /gmb/locations/{id}/reviews`, `GET /gmb/reviews/{id}`) — NEW field:**

```jsonc
{
  // ...every field already documented in §6/§27.1, plus:
  "reply": {              // NEW — summary of the review's CURRENT reply attempt, or null if none has ever been generated
    "workflow_status": "PUBLISHED",
    "origin": "AUTOMATION",
    "approved_by": "AUTOMATION_RULE",
    "published_text": "Thank you so much for your kind review!",
    "published_at": "2026-09-21T10:00:00+00:00",
    "publish_error": null,
    "hold_reason": null
  }
}
```

`reply` is a **subset** of `GmbReplyResponse` above — it deliberately excludes the draft/approved text itself and attempt/provider/model/timestamp metadata (available in full via `GET /gmb/reviews/{id}/reply` for a review the owner actually opens), keeping every list response bounded regardless of page size. It reflects the exact same `is_current` attempt that endpoint already exposes — never a second, competing definition of "current." On the list endpoint it is populated via **one batched query for the whole page** (never one query per review — this was the whole point of closing this gap; see the backend's own `GmbReplyGenerationAttemptRepository.get_current_by_review_ids` for the mechanism). It deliberately does **not** expose `review_revision_snapshot`/`star_rating_snapshot` (internal race-detection bookkeeping used only inside the automation worker) — those remain backend-internal.

### 27.7 GMB-10B-1 — Google service-item sync (backend-only, NOT exposed to the frontend)

`LocationService`'s existing profile-sync step (initial `enable_location`, and any future re-sync of the same location — the same call §15 already describes for `regular_hours`/`primary_category_name`/etc.) now also reads Google's `serviceItems` (the services actually configured on that Business Profile location — `structuredServiceItem`/`freeFormServiceItem`) from the same `locations.get` call, and persists a normalized snapshot on the backend's `GmbLocation.service_items` column.

**This field is deliberately NOT added to `GmbLocationResponse` (§6) or the frontend data model (§18) in this phase** — there is no new endpoint, no new response field, and no frontend work to do here. It exists purely as backend state, laying groundwork for a later, separate phase (automatic post-topic selection) that has not been implemented yet. `products/Sendlo` requires no changes for GMB-10B-1.

For completeness (backend source is authoritative — see `GmbLocation.service_items`'s own docstring in `app/models/gmb_location.py`): each stored item is either a resolved/unresolved structured service (`{"kind": "structured", "service_type_id", "display_name", "resolved", "description"?}`) or a free-form service (`{"kind": "free_form", "category", "display_name", "description"?, "language_code"?}`). `price` is never persisted. It is governed by the exact same Content-retention policy as every other profile field (§15) — cleared to `null` alongside `regular_hours` etc. once `google_content_expires_at` passes.

### 27.8 GMB-10B-2 — automatic Google-service post topic selection (backend-only, request/response contract unchanged)

`POST /gmb/locations/{id}/posts/generate` now automatically resolves a real topic when the owner doesn't supply one, instead of generating a generic "update from {business}" post. **The request/response schemas are byte-for-byte unchanged** — `GmbPostGenerateRequest.topic` remains `str | null`, optional, and `GmbPostResponse` gains no new field. `products/Sendlo` requires no changes and its existing optional topic field continues to work exactly as before; it may keep omitting `topic` and the backend now fills in something grounded instead of nothing.

**Priority** (evaluated entirely server-side, before the AI/template call — the model is never asked to choose a service):

1. **Explicit owner topic** — if `topic` is a non-empty string after trimming whitespace, it is used exactly as given (surrounding whitespace trimmed only; wording/casing never altered). A whitespace-only or empty `topic` is treated identically to an omitted one — automatic selection runs.
2. **A Google service actually configured on the location** — read from `GmbLocation.service_items` (GMB-10B-1's synced snapshot, §27.7). **No Google API call happens during generation** — this is a pure read of already-persisted data. Only services GMB-10B-1 could actually name are eligible: a resolved structured service (`resolved: true`) or any free-form service; an unresolved structured service (opaque `serviceTypeId`, no known display name) is never selectable and never surfaces its raw id as a "topic." When more than one service is eligible, the **least-recently-used** one is chosen (a service this location has never used as a post topic before is always preferred over one used previously); ties break on the service's own stable identity, deterministically — never randomly, never by an AI/relevance score.
3. **`GmbLocation.primary_category_name`** (the Google-owned category, not `GmbBusinessContext.category`, which remains separate, ordinary business context) — used only when no eligible Google service exists.
4. **No topic at all** — the pre-existing AI-COMMON-4 fallback (a generic update post), unchanged, used only when none of the above apply.

**Never invented**: no service, category, or topic is fabricated when the location has none — that case falls straight through to (4).

**Reproducibility**: every generation attempt now also records WHICH real topic drove it — `GmbPostGenerationAttempt.topic_kind`/`topic_key`/`topic_label` (backend-internal, not exposed on `GmbPostResponse`). This is independent of the AI's own wording — the model may paraphrase a selected topic like "Keratin Treatment" into a title like "Refresh Your Look with Keratin Treatment," but the stored identity always stays the canonical selection, never the generated phrasing. Historical posts generated before this phase have `NULL` topic identity and are never retroactively guessed/backfilled from their old title/body text.

### 27.9 GMB-10C — post content quality (backend-only, request/response contract unchanged)

`POST /gmb/locations/{id}/posts/generate` schemas are byte-for-byte unchanged; `products/Sendlo` needs no changes. What changed is server-side generation quality:

- **Length.** The provider output budget (`GMB_POST_AI_MAX_OUTPUT_TOKENS`) was the real cause of short posts — it caps the *whole* structured response (title + body + CTA text + JSON), not just the body — and the prompt explicitly asked for "short" copy. The default budget is now 700 tokens and the prompt asks for useful, complete posts that use the available space only when it helps, never padding, stopping naturally. `GMB_POST_AI_OUTPUT_MAX_CHARS` stays **1500**: Sendlo's own conservative operational ceiling for the post body, not a limit Google is documented to guarantee. 1500 is a maximum, not a target — a shorter post is normal and valid. An over-ceiling output is rejected (and follows the existing provider fallback/failure path); it is never truncated.
- **Grounding.** The model additionally receives the location's Google-owned category, address and website (from the already-synced `GmbLocation` row — no Google call during generation), alongside the selected topic (§27.8), which it must write *about* and may not replace. The phone number is never sent to the model.
- **Local SEO / AEO / GEO** are prompt guidance only (natural mentions, a clear opening, answering a likely customer question, geography limited to the supplied address) — no keyword quotas, and no ranking claims.
- **Mechanical output checks** on the generated body: obvious phone numbers, emails and URLs are rejected (the CTA is a separate, unchanged contract); conservative keyword-stuffing checks (business name / topic / address repeated excessively, or the same sentence twice in a row); and a small set of ungrounded-claim checks (discounts, prices, hours, awards/guarantees/"clinically proven", statistics, proximity claims) that pass only if the same text appears in the supplied input. Owner-typed edits are not subject to these AI-only checks.


### 27.10 GMB-10D — automatic post thumbnail generation (backend-only; NOT published to Google)

**Scope.** After a post's text is generated, validated and committed, the backend can generate ONE thumbnail image for it and store it. **Nothing is sent to Google in this phase** — no LocalPost media payload changes, no media endpoint is called, and publishing/approval behave exactly as before. Delivery to Google is GMB-10E (see §27.13). The only public contract change is the two additive, read-only fields `image_status` / `image_url` on `GmbPostResponse` (§6); `products/Sendlo` needs no changes and does not read them yet. Default is **off** (`GMB_POST_IMAGE_MODE=off`): no image, no provider call, no added latency, `image_status: null`.

**Lifecycle** (`GmbPostImageService`, per post attempt): lock (`gmb-post-image:{id}`, the same Redis idempotency-lock pattern as publishing) → resolve an image provider (else `SKIPPED`) → commit `PENDING` → build the text-free prompt → provider chain → validate → optional logo → deterministic composition → validate → upload → commit `SUCCEEDED` with provenance. It never raises into the caller. GMB-12C: in `remote` mode the owner's `POST …/posts/generate` request only queues it (see "Asynchronous images" below); `template` mode and recurring-series drafts still run it in-process (bounded by `GMB_POST_IMAGE_CHAIN_TIMEOUT_SECONDS`, default 90s).

**Failure policy.** TEXT SUCCESS + IMAGE FAILURE = the post stays fully usable; the failure is recorded on the same row (`image_status: "FAILED"`, internal `image_error_kind`: e.g. `TIMEOUT`, `RATE_LIMITED`, `SAFETY_REFUSAL`, `UNSUPPORTED_CAPABILITY`, `INVALID_IMAGE`, `STORAGE_ERROR`, `UNEXPECTED`). `SKIPPED` means it was not attempted: `DISABLED`, `NO_PROVIDER`, `CONFIG_UNAVAILABLE`, `NO_SUBJECT` (the post has no manual topic and no selected service — GMB-12C: the Google category alone is never a subject), or `POST_PUBLISHED` (the post was published before a queued image ran). There is no automatic retry loop: the provider fallback chain is the only retry (one attempt per provider, plus one extra provider when an output is rejected). Re-invoking the service for a `FAILED`/`SKIPPED`/`PENDING`/`EXPIRED` row is the explicit, bounded retry; a `SUCCEEDED` row is never regenerated or replaced, and a later failure never deletes a good image.

**Prompt and text exclusion.** The prompt is built only from the selected topic (GMB-10B-2), the Google primary category and a sanitized mood word from the brand tone — always JSON-quoted and introduced as data, never as instructions. It explicitly forbids any text, signage, phone numbers, URLs, QR codes, prices, fake badges/awards/certifications, UI screenshots, before/after or medical-style claims, political content and identifiable private people. Business name, address, phone, website, description, CTA, offer/event text, review text, ids and credentials are never sent. There is no OCR: the prompt, provider configuration and programmatic composition are the text-exclusion controls; deterministic checks only cover format, decodability, size, dimensions and blank/flat images.

**Provider capability model.** `sendlo_ai` provides a provider-neutral image contract (`ImageAdapter`, `ImageRouter`, typed `UNSUPPORTED_CAPABILITY` error): OpenAI (`images.generate`) and Gemini (`generate_content` with the IMAGE modality) are supported; xAI and unknown providers are explicitly unsupported and skipped, never faked. Since GMB-10D.3 the provider chain and the MODEL per provider come from Super Admin's central IMAGE configuration — see §27.12. Only the API keys are GMB-local. `GMB_POST_IMAGE_MODE=template` produces a deterministic text-free gradient for dev/CI, labelled `template`, never presented as AI.

**Logo.** Composed programmatically, never requested from the model and never recreated: the clean image is cropped to 3:2, then the location's owner logo is placed in an upper corner (GMB-12G-3 — previously bottom-right on a translucent white plate; see below) and a bounded JPEG is encoded. A missing, oversized, undecodable or unsupported logo is treated as "no logo", never substituted. Composition always restarts from the clean source, so a retry cannot stack a second logo. The logo source is the owner-uploaded, per-location logo described in §27.11 (GMB-10D.1 audited the alternatives; 10D shipped only the compositor side).

**Storage and provenance.** Objects go through the shared `MinioObjectStorage` wrapper into a dedicated public-read bucket (`MINIO_GMB_POST_IMAGES_BUCKET`, default `gmb-post-images`; readable so GMB-10E can hand Google a URL). Keys are opaque and deterministic per attempt (`thumbnails/<hmac>.jpg`): the attempt id is never in a public URL, and a retry — or a crash between upload and the DB commit — overwrites the same object instead of orphaning a new one. `GmbPostGenerationAttempt.image_*` records status, origin (`AI_GENERATED`), provider/model, key, content type, dimensions, size, whether a logo was applied, error kind and time. No secrets, prompts or raw provider responses are stored. Legacy rows keep `image_status = NULL`.

**GMB-12C — grounding.** The prompt carries the selected topic as `SUBJECT`, the ONE selected service (Google or owner, GMB-11G) and its description as `SERVICE`/`SERVICE DETAILS` (the only business facts; prices, phone numbers, URLs and emails are stripped from the description), and the Google category as `BUSINESS TYPE` explicitly marked context-only. Recent posts never reach the image prompt.

**GMB-12C — asynchronous images.** In `remote` mode, generate commits the text, sets `image_status: "PENDING"` and returns; the existing post-series worker claims the job (DB compare-and-swap, plus the per-attempt Redis lock) and runs the same lifecycle. A run still `PENDING` after `GMB_POST_IMAGE_STALE_PENDING_SECONDS` (default 600, never below chain timeout + lock margin + 60s) belongs to a dead worker and is re-run, at most `GMB_POST_IMAGE_MAX_ATTEMPTS` runs in total (default 2); then — or when a job is older than `GMB_POST_IMAGE_JOB_MAX_AGE_SECONDS` (default 24h) — it becomes `FAILED` with internal `image_error_kind: RECOVERY_EXHAUSTED`. Internal observability columns (never in the API): `image_attempt_count`, `image_started_at`, `image_rejection_reason`, `image_latency_ms`, `image_provider_attempts`. Publishing a post while its image is `PENDING` publishes text-only (`TEXT_ONLY_NO_IMAGE`), and the queued image is then skipped. The API response shape is unchanged.

**Retention.** Thumbnails are Sendlo-generated (not Google Content), so they follow their own lifecycle: the existing post retention worker also deletes objects older than `GMB_POST_IMAGE_RETENTION_DAYS` (default 90) and stale `PENDING` uploads, then marks the row `EXPIRED` (post text and provenance untouched; an expired image can be regenerated). Deletion is best-effort and idempotent. The 10F scheduling phase must account for this window.

**Deployment note (for 10E).** `GMB_POST_IMAGE_PUBLIC_BASE_URL` is expected to be served through an Nginx proxy location for the new bucket, like `/business-images/`; that infra location was not added in this phase.


### 27.11 GMB-10D.2 — owner logo upload + private logo storage (backend-only; no frontend UI yet)

**What it is.** A per-location, owner-controlled brand logo that the GMB-10D thumbnail compositor watermarks onto generated post thumbnails (§27.10). **Source logo: PRIVATE. Final thumbnail: PUBLIC.** The raw logo is never served, never linked, and never appears in any response; only the final composited JPEG is publicly readable (which is what a future Google publication step, GMB-10E, will fetch — 10E is not part of this phase and nothing is sent to Google here).

**Ownership.** The logo belongs to one `GmbLocation` (stored as `gmb_business_context.logo_object_key`), authorised by the same `user_id` → account → location check every other location endpoint uses (someone else's location is a `404`, never a `403`). One active logo per location; two locations of the same owner have independent logos even if visually identical. There is no shared "brand" entity. **The Review Service business logo is a separate asset and is not consumed at runtime** — no GMB↔Review mapping, import or call exists; a future owner-initiated import could be considered later.

**Endpoints** (both authenticated, per-user rate-limited):
- `POST /gmb/locations/{location_id}/logo` — `multipart/form-data`, field `file`. Returns the business-context response (`has_logo: true`). Creates the (otherwise empty) context row if the location has none yet.
- `DELETE /gmb/locations/{location_id}/logo` — idempotent (removing a logo that is not set succeeds). Returns the context response (`has_logo: false`), or `data: null` when the location has no context. Thumbnails already generated with the logo keep their pixels.

**Response.** `has_logo: boolean` is added (additively) to the business-context response (§6). The storage key, bucket and any URL are never returned, and `PUT .../context` cannot set the key.

**Upload validation.** The request body is read in 1 MB chunks and rejected past `GMB_LOGO_UPLOAD_MAX_BYTES` (5 MB) before it is buffered. Validation is by content, never by filename or declared type: payloads that look like markup (SVG, HTML, XML, script) are refused before any image library sees them; only genuinely decodable JPEG/PNG/WEBP pass (GIF/BMP/TIFF and everything else are refused); dimensions are bounded from the image header before any pixel decode (max 4096 px per side in, 16 px minimum; Pillow's decompression-bomb limit is left enabled and its warning is treated as an error); animated input deterministically uses its first frame; EXIF orientation is applied. The upload is then **re-encoded into a brand-new PNG** (transparency preserved, no EXIF/ICC/text metadata, longest side shrunk to at most 512 px, never upscaled), and that is what is stored — the uploaded bytes never are, which also defeats polyglot/appended-payload files. There is no OCR and no attempt to judge whether the pixels "look like a logo"; the owner is trusted with their own logo.

**Storage.** A dedicated bucket, `MINIO_GMB_LOGOS_BUCKET` (default `gmb-logos`), configured **private**: no anonymous policy (the shared storage wrapper now takes an explicit `public_read` option and, for a private bucket, actively removes any existing policy) and no public URL. Object keys are `{location_id}/{uuid}.png` — location-scoped, immutable, never derived from a filename, and every logo read/write/delete is confined to exactly that shape. This was verified against a real (disposable) MinIO: an anonymous request for a stored logo — and for the bucket listing — is refused with `403`, the credentialed server-side read works, and the public thumbnail bucket remains anonymously readable. Existing buckets (avatars, Review business images, GMB thumbnails) are unchanged.

**Replacement and removal.** Order: authorise → validate/normalise → write the new private object → point `logo_object_key` at it and **commit** → only then best-effort delete the previous object. If the commit fails the just-written object is cleaned up and the old logo stays. Removal clears the reference, commits, then best-effort deletes the object. Every replacement gets a fresh key; nothing is overwritten in place.

**GMB-12G-2 — local logo processing (internal; API unchanged).** Right after normalisation the logo is analysed locally with Pillow (never an AI/provider call, never sent anywhere): a logo with real transparency is kept as-is (`TRANSPARENT_ORIGINAL`); an opaque logo whose border is one uniform colour has that background removed by an edge-only flood fill — interior areas of the same colour that don't touch the outer background are preserved and no colour is ever erased globally (`BACKGROUND_REMOVED`); gradients/photos/varied borders keep their background (`BACKGROUND_KEPT`); undecodable or content-free logos are `FAILED`. A derived composite-ready `{location_id}/{uuid}.cutout.png` is stored beside the original in the same private bucket; status, content luminance and content bounds are stored on the context row. None of this is in any response. Replace/remove handle the original and the cutout together (both deleted only after commit). Logos uploaded before 12G-2 are processed lazily and once, on first image use (row-locked so concurrent generations don't duplicate it). Thumbnails use the cutout, then the original, then no logo; a logo problem never fails an image.

**GMB-12G-3 — logo placement and contrast (internal; API unchanged).** The logo's visible content (its trimmed content box — transparent canvas never counts) is fitted within 18% of the image width and 14% of its height (aspect kept, never upscaled, never clipped) and placed in the upper-left or upper-right corner, 3.5% (42 px) from the edges: whichever logo-sized corner region has the lower luminance standard deviation (less busy) wins, an exact tie goes to upper-right. There is no plate: the logo is drawn transparently over the image, and only when its content luminance is within 72 of the background beneath it is a soft, feathered opposite-tone halo (dark behind a light logo, light behind a dark one) drawn under it, shaped from the logo's own alpha — the logo pixels are never recoloured. The image prompt now asks for uncluttered space along the top edge (upper-left/upper-right) instead of the bottom-right. Output stays a 1200×800 JPEG within the same caps; media eligibility and publication are unchanged.

**GMB-12G-4 — owner logo preview + status.** `GET /gmb/locations/{location_id}/logo` (bearer auth, owner-only via the same ownership chain as every GMB route) returns the logo posts will use — the processed cutout, else the normalised original — as raw `image/png` bytes with `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`. It is NOT the JSON envelope on success; errors are the normal envelope (401 unauthenticated; 404 for no logo, an unknown location or another user's location). There is no query/path parameter naming an object: the bytes come from the requested location's own row only, and only a real PNG is ever served. It never processes or changes the logo. Because an `<img src>` cannot carry the bearer token, fetch it as a blob and render via `URL.createObjectURL` (revoke on change/unmount); key the cache on the context's `updated_at` so a replace/remove never shows the old image. Still never returned anywhere: object keys, bucket names, storage paths, presigned or public URLs. The context's `logo_processing_status` drives the status copy ("Transparent logo ready for posts." / "Background removed automatically." / "Background kept — upload a transparent PNG for best results." / "Logo processing needs attention. Posts can still be generated without the logo.").

**Retention.** The logo is owner-provided (not Google Content), so no age-based expiry applies: it lives until replaced or removed. Generated thumbnails follow their own 90-day lifecycle (§27.10). Deleting the logo does not alter old thumbnails; new generations simply carry no logo.

**Not done here.** Frontend upload UI, Review-logo import, scheduling. (Google media publication was delivered separately in GMB-10E, §27.13.)

### 27.12 GMB-10D.3 — central image provider + model (backend-only)

**Who controls what.** Super Admin chooses the image provider(s) and model(s) in the Admin Panel ("AI Image Generation", `review_ai.*` permissions) → Admin Service → Review Service table `review.ai_image_provider_configs` → GMB. It is independent of the text AI chain. No GMB `.env` edit, code change or restart is needed to switch provider or model.

**In GMB.** In `remote` mode, `get_image_generator` reads the central chain through `shared_image_provider_config_cache` (a second instance of the same cache class as the text chain: 60 s TTL, up to 300 s stale-but-served if Review Service is unreachable, single-flight refresh, 5 s failure cooldown, 10 s call timeout) via `ReviewServiceClient.get_effective_image_providers()` and builds `models = {provider: model}` from it. An admin change reaches GMB within about a minute; a generation already in flight finishes on the configuration it started with. If the configuration cannot be retrieved (never fetched, or older than the stale bound) the post records `image_status: SKIPPED / CONFIG_UNAVAILABLE`; the post text is unaffected and text generation is never touched.

**Credentials.** Central configuration carries only `provider/model/enabled/priority`. Keys stay local: `GMB_OPENAI_API_KEY`, `GMB_GEMINI_API_KEY`. A centrally enabled provider with no local key is skipped before any adapter is constructed (zero network calls); if nothing usable remains the post records `SKIPPED / NO_PROVIDER`. An empty or all-disabled central chain also gives `NO_PROVIDER`.

**Defensive filtering.** GMB drops any central row whose provider is not image-capable or whose (provider, model) pair is not in the static catalog (`sendlo_ai.image_catalog`) before building a router — a stale or malformed row can never reach an adapter or a request path.

**Fallback** (unchanged `ImageRouter` semantics): enabled providers only, ascending priority, one model per provider; transient failure → next provider; auth/config/model-unavailable/unsupported → skip that provider; rejected output → exactly one further provider; safety refusal → stop.

**Local settings.** `GMB_POST_IMAGE_MODE` (`off` default / `template` / `remote`) stays as the deployment-level switch — image generation remains off unless explicitly enabled, and creating central config does not turn it on. **Removed:** `GMB_POST_IMAGE_OPENAI_MODEL` and `GMB_POST_IMAGE_GEMINI_MODEL` (the local image-model settings); setting them has no effect, and no replacement model variable exists. **Cutover:** the central table starts empty and no local values are copied — until Super Admin saves an image chain, `remote` mode records `SKIPPED / NO_PROVIDER`. Timeouts, size limits and retention settings from §27.10 are unchanged.

### 27.13 GMB-10E — Google Local Post media publication (backend-only; request contract unchanged)

**What changed.** When a post is published (`POST /gmb/posts/{id}/publish`, still a bare `POST`), its own generated thumbnail (§27.10) is sent to Google as `LocalPost.media[]`:

```json
"media": [{"mediaFormat": "PHOTO", "sourceUrl": "https://<public host>/gmb-post-images/thumbnails/<40-hex>.jpg"}]
```

`sourceUrl` is the only data field Google supports for a LocalPost `MediaItem` (`dataRef` is not supported), and Google fetches it itself. `summary`, `callToAction`, `topicType` and `languageCode` are unchanged; no `scheduledTime` (scheduling is **not** implemented) and no location association is sent. A post with no usable image publishes text-only exactly as before — an image problem **never** fails an otherwise valid post. The only public API change is the additive, read-only `google_media_status` on `GmbPostResponse` (§6). `products/Sendlo` and the admin panel need no change and do not read it yet.

**Public serving.** Nginx exposes exactly one route, on both server blocks, in `infra/nginx/conf.d/sendlo.conf`: `location ~ "^/gmb-post-images/thumbnails/[0-9a-f]{40}\.jpg$"` → MinIO, `GET`/`HEAD` only, `Cache-Control: public, max-age=300` (deliberately **not** `immutable`: the key is deterministic per post, so a regenerated thumbnail overwrites the same key). The bucket root/listing, every other prefix, path traversal, MinIO's console/admin paths and the **private `gmb-logos` owner-logo bucket** have no route. The public URL is derived at read time from `GMB_POST_IMAGE_PUBLIC_BASE_URL` (must be a real public `http(s)` host — `localhost`, private/loopback IPs and single-label hosts are refused and the post publishes text-only) plus the stored key through the 10D storage abstraction; no URL is stored. Production must set that variable to the public origin (e.g. `https://sendlo.one/gmb-post-images`).

**Eligibility** (one function, `app/services/image/media_eligibility.py`; a cheap pre-flight — DB metadata plus one object `stat`, never an HTTP fetch of our own URL per publish). The thumbnail is attached only if: `image_status == SUCCEEDED`; `image_object_key` is exactly this post's deterministic thumbnail key (rules out another post's image, the private logo, provider raw output, traversal and external URLs); recorded type `image/jpeg`; short edge ≥ 250 px and size ≥ 10,240 bytes (Google's stated photo minimums) and ≤ `GMB_POST_IMAGE_MAX_BYTES` (Sendlo's own ceiling — Google states no maximum); the stored object exists and its size/content type match the recorded thumbnail; and the public base URL is Google-fetchable. `FAILED`, `PENDING`, `EXPIRED`, `SKIPPED` and legacy (`null`) images are text-only. **Known dev-only gap:** the `template` gradient generator (`GMB_POST_IMAGE_MODE=template`) can encode below 10,240 bytes for some prompts (about a quarter of sampled prompts); those publish text-only. Real provider output is hundreds of KB. 10D generation was not changed.

**Google response verification.** The returned resource `name` must be a local post of *this* location (otherwise nothing is persisted and the outcome is treated as unknown); state/summary/CTA checks are unchanged; media is checked only for the presence of a `PHOTO` item — Google's copy (`googleUrl`, output-only) is **not** compared with our `sourceUrl`, since Google hosts and may process its own copy. No photo item in an otherwise good response → `UNCONFIRMED`, the post is still `PUBLISHED`.

**Failure and retry semantics.** Google's create call has no idempotency key, so the guarantee is *at most one automatic create per approval, with owner-mediated recovery* — never a content- or list-based guess.
- `400`/`422` (typed `GoogleInvalidRequestError`, create only): Google created nothing. Whether the image is dropped depends on **structured evidence of media causality**: the text-only retry (one, immediate, same publish call) happens only when Google's standard error detail (`error.details[].fieldViolations[].field`, i.e. `google.rpc.BadRequest`) names at least one field and **every** named field is `media` or beneath it (`media[0].source_url`, `localPost.media[0].sourceUrl`, ...). If that retry succeeds → `PUBLISHED`, `google_media_status = TEXT_ONLY_MEDIA_REJECTED`; if it fails, the failure is recorded normally (`PUBLISH_FAILED`, or `PUBLISH_UNKNOWN` if ambiguous) and there is never a third create. Every other `400`/`422` — a summary/CTA/topicType/languageCode field, a mixed media+other list, prose that merely mentions "media", or **no field information at all** — is a normal `PUBLISH_FAILED` that **keeps the image**; the owner's retry re-sends the same thumbnail. Status code, message text and the mere presence of media are never used as evidence. Consequence: if Google ever rejects a bad image *without* naming the field, the post fails (retryably) instead of silently losing its image. Text-only payloads: unchanged.
- `401`: one forced token refresh then one retry (unchanged). `403`, `404`, `429`: `PUBLISH_FAILED`, retryable; the retry re-sends the **same stored image** URL.
- Timeouts, connection resets, `5xx` and any unclassified response: `PUBLISH_UNKNOWN` (unchanged; `409` on further publish until the owner `PUT`s an edit).
- A resource id from Google is persisted before any further check, so a retry reconciles by `GET` on that id instead of creating again (unchanged).
- **Crash window (new):** `google_create_started_at` is committed immediately before every create call and cleared when an outcome is recorded. A leftover marker with no resource id (process died between Google accepting and Sendlo recording) makes the next publish move the post to `PUBLISH_UNKNOWN` instead of creating a second post. The owner verifies on Google and edits to recover.
- The image is **never regenerated** on a publication failure; publishing performs no object-storage write or delete and never reads the private logo.

**Retention.** 10D keeps thumbnails 90 days (`GMB_POST_IMAGE_RETENTION_DAYS`), unchanged. Google fetches `sourceUrl` at (or shortly after) create time and keeps its own hosted copy, so expiry of the Sendlo object does not remove the image from an already published post. An `EXPIRED` image is text-only for any post published afterwards.

**Migration.** `c6e1b8d40a35` — additive, nullable `google_media_status` and `google_create_started_at` on `gmb.gmb_post_generation_attempts`; downgrade drops them. Neither is a Google-derived identifier; `google_create_started_at` is internal and never serialised.

**Not done here.** Customer/admin UI, auto-generation/auto-publishing, image-generation changes. (One-time scheduling was delivered separately in GMB-10F, §27.14 — Sendlo-owned; `scheduledTime` is still never sent to Google.)

### 27.14 GMB-10F — one-time post scheduling (backend-only; no frontend yet)

**What it is.** The owner can publish an **already approved** Update post **once**, at a future local time. Sendlo owns the schedule: nothing is sent to Google until the due time, and `LocalPost.scheduledTime` is **never used** (Google documents no scheduling window, edit or cancel behaviour, a `SCHEDULED` create response would be mis-recorded as published, and a Google-held post's resource id would expire — 30-day Content retention — before it could be cancelled). At the due time a dedicated worker claims the schedule atomically and calls the **existing** publish path, so OAuth, token refresh, 10E media, the 10E-FIX-1 fallback, Google verification and `PUBLISH_FAILED` / `PUBLISH_UNKNOWN` are all unchanged. A post with no schedule behaves exactly as before (publish-now, §13). **One-time only** — no recurrence.

**Endpoints** (`§4`): `POST|PUT|DELETE /gmb/posts/{post_id}/schedule`. The location is derived from the post — a `location_id` (or any extra field) in the body is a `422`. Ownership: another user's post is a `404`.

```jsonc
// POST /gmb/posts/{id}/schedule      (time_zone optional -> the location's default, else 422)
{ "scheduled_for_local": "2026-10-05T14:30", "time_zone": "Asia/Kolkata" }
// PUT  /gmb/posts/{id}/schedule      (same + the version the client last saw)
{ "scheduled_for_local": "2026-10-06T09:00", "time_zone": "Asia/Kolkata", "version": 1 }
// DELETE has no body. Every response:
{ "success": true, "message": "Post scheduled", "data": {
    "id": "…", "post_id": "…", "status": "SCHEDULED", "version": 1,
    "scheduled_for": "2026-10-05T09:00:00Z",        // the ONLY execution time (UTC)
    "time_zone": "Asia/Kolkata", "scheduled_for_local": "2026-10-05T14:30", "utc_offset": "+05:30",
    "created_at": "…", "cancelled_at": null, "published_at": null,
    "failure_reason": null, "failure_message": null } }
```
The response never carries the claim token, attempt counters, worker/lock state, the image key or any Google/storage detail.

**Schedule states** (`status`; separate from the post's `workflow_status`, which stays `APPROVED` until it is really published):

| status | meaning | terminal |
|---|---|---|
| `SCHEDULED` | waiting for `scheduled_for`; editable, cancellable, reschedulable | no |
| `PUBLISHING` | claimed by the worker; **every** owner mutation (edit / cancel / reschedule / publish-now) is refused with `409` | no |
| `PUBLISHED` | the existing publish path created the post (`published_at` set) | yes |
| `FAILED` | a definitive failure — Google rejected the publish (`failure_reason: PUBLISH_FAILED`) or a fire-time precondition failed (`IMAGE_UNAVAILABLE`, `LOCATION_CONTENT_EXPIRED`, `LOCATION_DISABLED`, `ACCOUNT_DISCONNECTED`, `POST_NOT_APPROVED`, `POST_TYPE_UNSUPPORTED`, `SCHEDULE_INTEGRITY`, `CLAIM_ABANDONED`, `CONCURRENT_OPERATION`, `OWNERSHIP_CHANGED`). **Never auto-retried** | yes |
| `UNKNOWN` | the Google create outcome is ambiguous (mirrors `PUBLISH_UNKNOWN`). **Never auto-retried**; the owner verifies on Google, then edits | yes |
| `CANCELLED` | owner cancel (`OWNER_CANCELLED`), publish-now (`SUPERSEDED`), post edited (`POST_EDITED`), or already published (`POST_ALREADY_PUBLISHED`) | yes |
| `MISSED` | the due time passed by more than the grace window (default 15 min — e.g. worker outage): **not published late** (`failure_reason: OVERDUE`) | yes |

**Approval.** Only an `APPROVED` `UPDATE` post can be scheduled (`409` for GENERATED / EDITED / PUBLISH_FAILED / PUBLISH_UNKNOWN / PUBLISHED, `422` for OFFER / EVENT). Scheduling **never implies approval** and never changes the post. Generation happens at draft creation, as today — nothing is generated at scheduling or fire time, so the approved text and the stored thumbnail are exactly what publishes.

**Edit / cancel / reschedule / publish-now.**
- **Edit** (`PUT /gmb/posts/{id}`) of a post with a `SCHEDULED` schedule cancels it (`POST_EDITED`) in the same transaction and reverts the post to `EDITED`: re-approve, then schedule again — the old time is **not** preserved. If the schedule is already `PUBLISHING`: `409`.
- **Cancel** (`DELETE`): `SCHEDULED → CANCELLED`; repeating it is safe (`200`, same object). `409` if `PUBLISHING` ("already being published") or already finished; `404` if the post never had a schedule.
- **Reschedule** (`PUT`): only while `SCHEDULED`; the **same row** is updated and `version` incremented (never a second active schedule). A stale `version` is `409` (reload and retry). It is re-validated exactly like a create.
- **Publish-now** (`POST …/publish`): atomically supersedes a `SCHEDULED` schedule (`SUPERSEDED`), then publishes through the unchanged path; `409` if the scheduler already claimed it. Whichever of publish-now and the worker's claim commits first wins; the loser gets `409`/nothing — a scheduled post can never be published twice.

**Timezone.** Neither Sendlo nor Google's Business Information API stores a location timezone, so the owner supplies an **IANA** name (never an offset, abbreviation, address guess or browser default). The optional default lives on the location's business context (`time_zone`, above); each schedule **copies** the zone it was created under, so changing the default later never moves an existing schedule. The server resolves the owner's local wall time to a UTC instant with Python `zoneinfo` (`tzdata` is a declared dependency): a **nonexistent** local time (DST spring-forward gap) is `422` and never shifted; an **ambiguous** one (fall-back overlap) resolves to the **first occurrence**, persisted as UTC, and `utc_offset` echoes the resolved offset. `scheduled_for` (UTC) alone drives execution; `scheduled_for_local` + `time_zone` are a display snapshot.

**Windows and retention bounds** (all against **database** time): at least **5 minutes** ahead (`GMB_POST_SCHEDULE_MIN_LEAD_SECONDS`), at most **30 days** (`GMB_POST_SCHEDULE_MAX_WINDOW_DAYS`), and never at or after `min(location Google-content expiry − 1 h, expected image expiry − 1 h)`. The location's Google identifier is cleared 30 days after the last discovery/enable and nothing renews it, so the effective window can be much shorter than 30 days; the `422` says the latest allowed time. Scheduling does not extend any retention and never triggers discovery. At fire time a cleared/expired location identifier fails the schedule (`LOCATION_CONTENT_EXPIRED`) — the owner re-runs discovery, then publishes or schedules again.

**Images.** If the post has a `SUCCEEDED` thumbnail when scheduled it must be currently publishable (the 10E pre-flight), and the schedule snapshots `expects_image` + the image key. At fire time the same image must still be exactly that one (same key, still `SUCCEEDED`, object present, JPEG, recorded size, eligible) or the schedule fails with `IMAGE_UNAVAILABLE` — it **never silently publishes text-only and never regenerates**. A post with no image stays text-only, as in 10E.

**Worker & claim.** `gmb-post-schedule-worker` (`app/workers/post_schedule_worker.py`, own compose service, same image) is a DB-scan worker — no RabbitMQ. Every pass: (1) `SCHEDULED` rows more than the grace window overdue → `MISSED`; (2) stale `PUBLISHING` claims (older than the claim TTL) are taken over and resolved from the post's own 10E state; (3) due rows (`scheduled_for <= DB now()`, oldest first) are claimed with a **conditional UPDATE** (`WHERE status='SCHEDULED' AND …`) — exactly one worker/owner-operation wins — bounded by batch size, a per-location cap (fairness) and a global concurrency limit. Settings (`GMB_POST_SCHEDULE_*`): poll interval 20 s, batch 50, concurrency 5, 2 per location per pass, claim TTL 600 s, overdue grace 900 s, max claim attempts 3. Several replicas may run safely. SIGTERM shuts down gracefully.

**Idempotency / ambiguity (honest).** Three layers: one active schedule per post (partial unique index), the atomic claim, and the existing 10E crash marker / persisted resource id / `PUBLISH_UNKNOWN`. Google's create has **no idempotency key**, so this is **not exactly-once**: it is *at most one automatic create attempt per approved post, with owner-mediated recovery*. Publish outcome mapping: `PUBLISHED → PUBLISHED`; `PUBLISH_FAILED → FAILED`; `PUBLISH_UNKNOWN → UNKNOWN` (never retried, never re-scheduled automatically). A worker that dies mid-publish leaves `PUBLISHING`; recovery inspects the post — resource id present → reconcile by the existing Google `GET` (no new create); create marker present without a resource id → `UNKNOWN`; neither → the claim died before publishing began, so a **bounded** re-queue; never a blind retry.

**Migration.** `d5f2a8c1e703` — additive: table `gmb.gmb_post_schedules` (+ partial unique index `uq_gmb_post_schedules_active_per_post`, `(status, scheduled_for)`, `(gmb_location_id, status)`, `(post_id, created_at)`) and nullable `gmb.gmb_business_context.time_zone`. Downgrade drops exactly those.

**What 10H (the customer UI) will need to change** — `products/Sendlo`, **not** touched by 10F: `src/types/gmb.ts` (schedule + status types, the `schedule` field, the still-missing 10D/10E `image_*`/`google_media_status` fields, context `time_zone`), `src/api/gmb.ts` (schedule/reschedule/cancel calls), `src/hooks/gmb/useGmbPosts.ts` (mutations + invalidation), `src/lib/gmbPost.ts` (`postGuards`: cancel/reschedule while `SCHEDULED`; edit cancels), `src/components/gmb/post-workflow-actions.tsx` (Schedule beside Publish now), `post-detail.tsx` and `posts-panel.tsx` (scheduled state, time shown in the schedule's zone), `workflow-status-badge.tsx`, the context form (timezone selector), and the `src/test/gmb-contract/` fixtures.

**Not done here.** Scheduling UI, bulk/calendar views, Google `scheduledTime`. (Recurrence itself was delivered separately in GMB-10G, §27.15.)

### 27.15 GMB-10G — recurring post series (backend-only; no frontend yet)

**What it is.** A recurring SERIES definition that produces one-time occurrence SLOTS inside a short rolling horizon; each slot gets its OWN newly generated draft (never a repeated body/image), which the owner approves like any other post, and approval converts it into an ordinary 10F one-time schedule. Google still never sees recurrence — `recurrenceInfo`/`scheduledTime` are not used; every published occurrence is an ordinary immediate Local Post through the unchanged 10E path. One occurrence = one post attempt; one attempt publishes at most once.

```
GmbPostSeries (recurrence pattern + content template)
  └─ GmbPostSeriesOccurrence  (one slot, identity = local date)
       ├─ post  → a NEW GmbPostGenerationAttempt (own text + image)
       └─ schedule → the existing 10F GmbPostSchedule, created only once the post is APPROVED
```

**Recurrence** is structured (no cron): `frequency_unit` `DAY` (`interval` 1–30; 1 = daily, 2 = alternate days) or `WEEK` (`interval` 1–4, one or more `weekdays`), one `local_time` per series. `start_date` is today-or-later and immutable; `end_date` or `max_occurrences` (≤ 366) are mutually exclusive end conditions (never both). No monthly/yearly recurrence and no multiple-times-per-day.

```jsonc
// POST /gmb/locations/{id}/post-series   (time_zone optional -> location's context default)
{ "frequency_unit": "WEEK", "interval": 1, "weekdays": ["MON", "THU"], "local_time": "09:00",
  "time_zone": "Asia/Kolkata", "start_date": "2026-10-01", "max_occurrences": 12,
  "template": { "topic_mode": "AUTO", "cta_action_type": "CALL" } }
// Every response (create/get/list/update/pause/resume/cancel):
{ "id": "…", "gmb_location_id": "…", "status": "ACTIVE", "paused_reason": null,
  "frequency_unit": "WEEK", "interval": 1, "weekdays": ["MON", "THU"], "local_time": "09:00",
  "time_zone": "Asia/Kolkata", "start_date": "2026-10-01", "end_date": null, "max_occurrences": 12,
  "template": { "topic_mode": "AUTO", "topic": null, "details": null, "cta_text": null,
                "cta_action_type": "CALL", "cta_url": null },
  "version": 1, "pattern_version": 1, "consecutive_failures": 0, "consecutive_unapproved": 0,
  "created_at": "…", "updated_at": "…", "paused_at": null, "cancelled_at": null, "completed_at": null }
```
**Create idempotency (`Idempotency-Key`).** Creating a series is not naturally idempotent, so a client that resends after a lost reply (offline, timeout, 5xx) would otherwise create a second series. Send an `Idempotency-Key` header — a cryptographically random value generated by the client for ONE logical create attempt (a UUIDv4 is ideal; 16–128 characters from `A-Z a-z 0-9 . _ : -`, otherwise 422 `INVALID_IDEMPOTENCY_KEY`) — and keep resending the SAME key with the SAME body until a definite answer arrives.
- **Scope**: the authenticated user + the location in the URL + this create operation. The same value used by another user or for another location is unrelated. Ownership is checked on every request, replays included (404 for a location you don't own — a key never reveals another owner's series).
- **Same key, same request** → `200` with the ORIGINAL response `data` (the original series id and its snapshot at creation; read the current state with `GET /gmb/post-series/{id}`), header `Idempotent-Replayed: true`, and nothing is created. This holds even if a new create would now be refused (e.g. the active-series cap is now reached or `start_date` has passed): the original request already succeeded.
- **Same key, different request** → `409` with `errors[0].code: IDEMPOTENCY_KEY_MISMATCH`; the original attempt is untouched. "Same request" compares the validated body canonically (defaults included, so `approval_mode` and every `template` field count; `weekdays` order does not). Use a new key for a new request.
- **Concurrent requests with one key**: at most one series is ever created (a database unique constraint on the scope, plus the location row lock); the others replay its response (or get the 409 above if their body differs).
- **What is recorded**: only a COMMITTED create (in the same database transaction as the series). Any refusal (`409` cap/eligibility, `422`, `404`), a `429`, a rolled-back or crashed request records nothing — the key stays usable, and resending it re-evaluates the request normally. Errors are therefore never replayed.
- **Rate limit**: replays count toward `gmb-post-series-create` (10/60s) like any request; a `429` executed nothing and can be retried with the same key.
- **Retention**: the record lives as long as its series (deleted with it); there is no expiry. Any future purge will keep records for at least 30 days, so a client may safely resend an unresolved key for up to 30 days.
- **Without the header** the endpoint behaves exactly as before and has NO duplicate protection (kept for older clients).

The response never carries claim tokens, generation locks, worker state, storage keys, provider keys or OAuth data. `template.topic_mode: "AUTO"` rotates services/category per occurrence through the existing 10B-2 selection (never a fixed service for the whole series); `"MANUAL"` uses `template.topic` for every occurrence. `template.cta_*` is the OWNER-INPUT-ONLY structured CTA (GMB-8) pre-filled onto each new draft — the AI generation service itself remains completely CTA-unaware, unchanged.

**Series states**: `ACTIVE ⇄ PAUSED` (with a `paused_reason`: `OWNER`, `LOCATION_DISABLED`, `ACCOUNT_DISCONNECTED`, `LOCATION_CONTENT_EXPIRED`, `CONSECUTIVE_FAILURES`, `NO_APPROVALS`, `OWNERSHIP_CHANGED` — Task 9B: created by the Google account's previous Sendlo user; it can't be resumed, create a new series), then terminal `COMPLETED` or `CANCELLED`. A `COMPLETED` series cannot resume — create a new one.

**Occurrence states** (mirrored from — never re-implemented from — the existing 10E/10F outcomes): `PENDING_GENERATION → GENERATING → AWAITING_APPROVAL → SCHEDULED → PUBLISHING → PUBLISHED | FAILED | UNKNOWN | MISSED`, plus `GENERATION_FAILED`, `EXPIRED` (never approved in time), `SKIPPED`, `CANCELLED`.

```jsonc
// GET /gmb/post-series/{id}/occurrences  (paginated; ?status= filters)
{ "id": "…", "series_id": "…", "occurrence_date": "2026-10-05", "scheduled_local": "2026-10-05T09:00",
  "scheduled_for": "2026-10-05T03:30:00Z", "time_zone": "Asia/Kolkata", "utc_offset": "+05:30",
  "dst_adjusted": false, "status": "AWAITING_APPROVAL", "post_id": "…", "schedule_id": null,
  "failure_reason": null, "failure_message": null, "generation_block_reason": null,
  "created_at": "…", "updated_at": "…" }
```

**Pre-generation blocks (GMB-11F).** `generation_block_reason` (nullable, additive — absent/`null` on older rows) is a stable code set when the occurrence's latest generation try was refused **before any AI call**, so no post and no generation attempt exist for it. Codes: `NO_TOPIC_AVAILABLE` — an `AUTO` series whose location has no eligible Google service (the business category is never used as a topic — GMB-11C); the occurrence still follows the normal retry path (`PENDING_GENERATION` + `failure_reason: GENERATION_RETRY`, then `GENERATION_FAILED`, counted by the breaker). `TOPIC_UNRELATED` (GMB-12G-1) — a `MANUAL` series whose topic the AI judged unrelated to the business (that first try did reach the AI and left a FAILED attempt; later occurrences are refused before any AI call); it is deterministic, so the occurrence goes straight to `GENERATION_FAILED` with no retry, still counted by the breaker. Creating or editing a `MANUAL` series to a topic already judged unrelated at that location returns 422 with `block_reason: TOPIC_UNRELATED`; a new topic is never judged at creation. In both cases `failure_message` carries a plain-language explanation. Render from the code when you recognise it (e.g. "add services in Sendlo or sync them from your Google Business Profile, or set a manual topic" — GMB-11G); fall back to `failure_message` otherwise. It is `null` for AI/provider/content-validation failures, which keep their existing `failure_message`; it is cleared when a later try succeeds or fails for another reason.

**Owner service catalog (GMB-11G).** Owners can list the services/offerings their business actually provides, in Sendlo, independently of Google. These are Sendlo data: **never written to Google**, and unaffected by profile syncs and the 30-day Google-content retention sweep (which can empty the Google service snapshot). Google services and active owner services form ONE pool for AUTO topic selection (least-recently-used rotation; manual topic still wins; no service in either pool → `NO_TOPIC_AVAILABLE`) and for AI grounding (an owner service and its description are business facts; recent posts never are).

```jsonc
// GET /gmb/locations/{location_id}/services   — merged, read-only view
{ "items": [
    { "name": "Hair Coloring", "description": "Root touch-ups", "source": "BOTH",   // GOOGLE | OWNER | BOTH
      "eligible_for_auto": true,
      "owner_service": { "id": "…", "name": "hair coloring", "description": "Root touch-ups", "active": true,
                         "created_at": "…", "updated_at": "…" } },             // null for Google-only entries
    { "name": "Haircut", "description": null, "source": "GOOGLE", "eligible_for_auto": true, "owner_service": null } ],
  "eligible_for_auto_count": 2, "owner_services_count": 1, "owner_services_limit": 100 }

// POST /gmb/locations/{location_id}/owner-services   — one item or a pasted list (split client-side, one per line)
{ "items": [ { "name": "Hair Spa" }, { "name": "Facial", "description": "60 minutes" } ] }   // 1–50 items
// → { "created": [ <owner_service> … ], "skipped": [ { "name": "facial", "reason": "DUPLICATE" } ] }

// PATCH /gmb/owner-services/{owner_service_id}   { "name"?, "description"? (null clears), "active"? }
// DELETE /gmb/owner-services/{owner_service_id}
```

Rules: names/descriptions get the same normalisation as Google labels (whitespace collapsed, control characters removed, wording/case kept); name 1–255 chars, description ≤ 300. Duplicates are **case-insensitive exact matches only** ("Hair Colour" and "Hair Coloring" are different services): on create they are skipped and reported, never an error; renaming onto an existing name is `409`. Any invalid item, more than 50 items, or exceeding the per-location limit (`GMB_OWNER_SERVICES_MAX_PER_LOCATION`, default 100, counting active and inactive) rejects the whole request with `422` — nothing is written. A Google service and an owner service with the same name are ONE logical service (`source: BOTH`; its rotation history continues; the owner's description is preferred). Google entries are read-only. Ownership is the usual user → account → location chain: another owner's location or service is `404`. Migration `c5e8a2f71d09` (after `a7c2e5d91b34`) adds the table.

**Approval is per occurrence, rolling — never automatic.** Only `POST /gmb/posts/{id}/approve` (unchanged) creates the 10F schedule for a series draft, via an inline hook right after approval commits; an idempotent worker backstop recovers a hook that never ran (a crash, a transient failure). A draft not approved by its due time becomes `EXPIRED`, never backfilled; **3 consecutive** `EXPIRED`/failed occurrences auto-pause the series (`NO_APPROVALS` / `CONSECUTIVE_FAILURES`); a `PUBLISHED` occurrence resets both counters. A failed occurrence never blocks the next one.

**Timezone/DST**: reuses the 10F `zoneinfo` infrastructure — the series' IANA zone and local time drive LOCAL-CALENDAR-DATE recurrence math (never `scheduled_for + N hours`), each occurrence gets its own UTC `scheduled_for`. A spring-forward GAP shifts the local time forward and sets `dst_adjusted: true` (unlike 10F's one-time reject-and-ask-again, there is no human present for a future occurrence); a fall-back overlap resolves to the first occurrence, same as 10F.

**Materialization** is a rolling ~7-day horizon (never the whole series), bounded by `location Google-content expiry − 1h`; a slot inside the minimum generation lead (2h) is never created (no late/backfill drafts); at most ~8 open and 7 awaiting-approval occurrences per series. **Retention is unaffected**: images are generated within the horizon (well inside the 90-day window) and the location/post/image retention windows are exactly the existing 10D/10F ones — 10G never extends them.

**Pause** stops materialization/generation and cancels future non-`PUBLISHING` occurrence schedules (`SERIES_PAUSED`); a `PUBLISHING` occurrence always finishes. **Resume** requires eligibility to already be fixed (e.g. re-run discovery for `LOCATION_CONTENT_EXPIRED`), never backfills, and continues from the ORIGINAL recurrence anchor (no phase shift). **Skip** (`POST …/occurrences/{id}/skip`) removes one slot without touching the series or recreating it later; `409` once `PUBLISHING`/`PUBLISHED`. **Series edits**: a pattern change (frequency/interval/weekdays/time/zone/end condition) bumps `version` **and** `pattern_version` and re-derives future, not-yet-`PUBLISHING` occurrences; a template-only change (topic/details/CTA) applies to future drafts only — an already-generated draft is never rewritten. `start_date` is not editable.

**Idempotency**: occurrence identity is `(series_id, local occurrence_date)` — never a UTC time, never a row id — via `INSERT … ON CONFLICT DO NOTHING`, so concurrent workers never create the same slot twice; draft generation is a DB compare-and-swap claim (`PENDING_GENERATION → GENERATING`, at most one `SUCCEEDED` draft per occurrence via a partial unique index); scheduling reuses the unchanged 10F guarantees (at most one automatic Google create attempt per approved post, owner-mediated recovery after `UNKNOWN`).

**Worker.** `gmb-post-series-worker` (`app/workers/post_series_worker.py`, own compose service, same image) is a DB-scan worker — no RabbitMQ, never publishes directly. Each pass: mirror 10F outcomes onto occurrences (+ breaker), schedule approved-but-unscheduled drafts (the backstop), expire unapproved-and-due drafts, materialize new slots, recover stale generation claims, claim and generate drafts (bounded concurrency, since AI calls are slow), complete finished series. Settings: `GMB_POST_SERIES_*` — horizon (7d), min generation lead (2h), max open (8) / awaiting-approval (7) occurrences, active-series cap (3/location), breaker threshold (3), generation concurrency (2) and per-location cap (1), generation attempts (3) with a 30-min retry delay, claim TTL (900s), poll interval (30s).

**Migration.** `e8a3c6d1f924` — additive: tables `gmb.gmb_post_series` and `gmb.gmb_post_series_occurrences` (unique `(series_id, occurrence_date)`, plus the indexes listed in the model), and nullable `gmb.gmb_post_generation_attempts.series_occurrence_id` (FK `ON DELETE SET NULL`, partial unique for one `SUCCEEDED` draft per occurrence). `gmb_post_schedules` is untouched.

**What 10H (the customer UI) will need to change** — `products/Sendlo`, **not** touched by 10G: everything listed in §27.14 for one-time scheduling, plus a series list/create/edit form (frequency, weekdays, local time, start/end), pause/resume/cancel controls, an occurrence history view with a per-occurrence approval queue, and a skip control.

**Not done here.** Scheduling/recurrence UI, Google native recurrence, monthly/yearly frequency, an automatic profile-refresh system, changes to the 10E publish path or the 10F executor.

### 27.16 Mobile integration notes and synchronous-generation timeouts (documentation-only, 2026-10-03)

No backend change; this section only documents existing behaviour, verified against `main` @ `9ce9b53`
and `infra/nginx/conf.d/sendlo.conf`. Longer mobile walkthrough:
[`frontend-integration/14-gmb.md`](frontend-integration/14-gmb.md).

**Deep link.** `POST /gmb/oauth/connect` with `platform: "ios" | "android"` makes the callback redirect to
`GMB_CONNECT_IOS_REDIRECT_URL` / `GMB_CONNECT_ANDROID_REDIRECT_URL`, both defaulting to
`sendlo://gmb/callback?gmb=connected|failed&reason=…` (§3). Open `authorization_url` with the system
auth session (`openAuthSessionAsync`), not a WebView. After any return, cancelled ones included, re-read
`GET /gmb/accounts`; the query string is only a hint. The router snippet is in handbook Chapter 15 §15.4.

**AI generation runs inside the request.** `POST /gmb/reviews/{id}/reply`, `POST …/reply/regenerate` and
`POST /gmb/locations/{id}/posts/generate` call the AI provider chain synchronously. The chain budget is
45 s (`GMB_REPLY_AI_CHAIN_TIMEOUT_SECONDS`, `GMB_POST_AI_CHAIN_TIMEOUT_SECONDS`; 15 s per provider), and
post generation has an outer 50 s wait.

**Proxy timeout (not fixed).** The `/api/v1/gmb` Nginx location has no `proxy_read_timeout` override, so
the global 30 s from `infra/nginx/nginx.conf` applies. A generation that runs past 30 s returns
**`504` from Nginx while gmb-service continues and may persist the result**. (For comparison,
`/api/v1/r` is raised to 90 s for the same reason; `/api/v1/gmb` is not.) Until that changes:

| On a `504` / client timeout from | Server-side retry semantics | Client must |
|---|---|---|
| `POST …/reply` | Returns the existing reply if one exists; a per-review lock (chain + 40 s margin ≈ 85 s) gives a concurrent call `409 "A reply is already being generated for this review"` | `GET /gmb/reviews/{id}/reply` first; only call generate again if there's still no draft |
| `POST …/reply/regenerate` | A new attempt per success; same lock | `GET …/reply` and compare before regenerating again |
| `POST …/posts/generate` | **No lock, not idempotent**: each success is a new draft | `GET /gmb/locations/{id}/posts?page=1` (newest first) for a draft created after the request; **never resubmit blindly** |

Set client timeouts for these three calls to at least 60 s and never auto-retry them.

### 27.17 GMB-12H-1 — update / unpublish an already-published Local Post on Google

Two explicit owner actions on a `PUBLISHED` post. Both address **only** the post's stored Google resource id (internal, never in a response); neither ever creates a Google post, searches Google's posts, or touches media. `PUT /gmb/posts/{id}`, `approve`, `publish`, `PUBLISH_FAILED` and `PUBLISH_UNKNOWN` behave exactly as before.

**New response fields on every post (`GmbPostResponse`, additive):**

| Field | Type | Meaning |
|---|---|---|
| `google_updated_at` | ISO datetime \| null | Last **confirmed** in-place update on Google |
| `google_deleted_at` | ISO datetime \| null | When the post was confirmed removed from Google (or Google reported it already gone) |
| `can_update_on_google` | boolean (computed) | `true` iff `workflow_status == "PUBLISHED"`, `post_type == "UPDATE"`, and the Google link exists and has not expired |
| `can_unpublish_from_google` | boolean (computed) | `true` iff `workflow_status == "PUBLISHED"` and the Google link exists and has not expired |

Both timestamps describe the post's *current* Google post: an ordinary edit (`PUT /gmb/posts/{id}`), which already clears the Google link, also resets them to `null`, so a re-published version starts fresh (the full history stays in the server-side audit trail).

`workflow_status` gains one value, **`UNPUBLISHED`** (see §8). **Show the two actions only from the two `can_*` flags** — never derive them from `workflow_status`. Treat a missing flag (older backend) as `false`.

**`POST /gmb/posts/{post_id}/google-update`** — body is the complete content, same five keys and full-replace semantics as `PUT /gmb/posts/{id}` (`extra` keys → `422`):

```json
{ "title": "Winter hours", "body": "We now open at 8am on weekdays.", "cta_text": null, "cta_action_type": "LEARN_MORE", "cta_url": "https://example.com/hours" }
```

- Validated exactly like an edit (same `422` messages, e.g. `"Invalid post body (too_short)"`).
- Google is changed first (`summary`, plus `callToAction` whenever a structured CTA is set or being removed). **Only after Google confirms** are `edited_*` and `approved_*` set to this content and `google_updated_at` set. The post stays `PUBLISHED` on the same Google post; `published_at` is unchanged.
- `title` and `cta_text` are stored but are not sent to Google (as with publish).
- On any failure nothing changes in Sendlo; retrying is always safe (re-applying the same change cannot create a duplicate). Never auto-retry.

**`DELETE /gmb/posts/{post_id}/google`** — no body.

- Deletes the exact Google post. A Google "not found" counts as deleted. **Only a confirmed delete** moves the post to `UNPUBLISHED` (`google_deleted_at` set, Google link cleared); a failed delete leaves it `PUBLISHED`.
- Repeating it on an `UNPUBLISHED` post returns `200` with the post, no Google call.
- Always confirm with the owner first — it removes the post from their public profile and cannot be undone.

**Errors** use the normal envelope; `errors[0].reason` is a stable code (never display it — map it):

| HTTP | `reason` | When |
|---|---|---|
| 404 | — | Not the owner's post / not found (standard) |
| 409 | `NOT_PUBLISHED` | Post is not `PUBLISHED` (includes `PUBLISH_UNKNOWN`, `PUBLISH_FAILED`, `UNPUBLISHED` for update) |
| 409 | `GOOGLE_LINK_UNAVAILABLE` | The Google link was cleared (30-day retention) or does not belong to this location |
| 409 | `LOCATION_UNAVAILABLE` / `ACCOUNT_DISCONNECTED` | Location gone / Google account disconnected |
| 409 | `GOOGLE_POST_NOT_FOUND` | Update only: Google says the post no longer exists (unpublish to record that) |
| 422 | `UNSUPPORTED_POST_TYPE` | Update of an `OFFER`/`EVENT` post |
| 422 | `INVALID_CONTENT` | Content failed validation |
| 409 | `GOOGLE_AUTH_FAILED` | Google rejected the account's stored authorization (`invalid_grant`); the account is now disconnected — show a reconnect prompt, never auto-retry (§16) |
| 502 | `GOOGLE_AUTH_FAILED` / `GOOGLE_PERMISSION_DENIED` / `GOOGLE_RATE_LIMITED` / `GOOGLE_REJECTED` | Google refused (`GOOGLE_AUTH_FAILED` here: the access token was still rejected after one refresh) |
| 502 | `GOOGLE_RESPONSE_MISMATCH` | Update only: Google did not confirm the content as sent |
| 502 | `GOOGLE_UNAVAILABLE` | Network/timeout/5xx — outcome unconfirmed, nothing changed in Sendlo, safe to retry |
| 429 | — | Rate limit (`gmb-post-google-update` / `gmb-post-google-unpublish`, 10/60s each) |

**Audit:** every request and outcome is recorded server-side in the append-only `gmb.gmb_post_google_actions` table (user, post, Google resource id — cleared with the post's own 30-day retention —, action `GOOGLE_UPDATE`/`GOOGLE_DELETE`, outcome `REQUESTED`/`SUCCEEDED`/`FAILED`, reason, safe error, timestamp). Not exposed by the API.

**Not in scope:** automatic publishing, `PUBLISH_UNKNOWN` tooling, OFFER/EVENT publishing, CTA suggestions, changing a post's image on Google.

### 27.18 GMB-12H-2 — consented auto-approval of recurring-series posts (backend-only; no frontend yet)

The system may approve a **recurring-series** Local Post on the owner's behalf; it is then scheduled and published by the **existing** 10F schedule and 10E publish path. One-time schedules and ordinary (non-series) posts never have an automatic path. **No new post or occurrence state exists** — an auto-approved occurrence moves AWAITING_APPROVAL → SCHEDULED exactly as after an owner approval; anything the system will not approve simply stays in AWAITING_APPROVAL for the owner.

**Three switches, all required** (any one off ⇒ ordinary manual approval):

1. `GMB_POST_AUTO_APPROVAL_ENABLED` (deployment flag, **default false**) — reported as `feature_enabled`.
2. The location: automation `status = AUTOMATION_ENABLED`, `post_mode = AUTO_SERIES`, and an active post consent acknowledging the **current** `current_post_consent_text_version`.
3. The series: `approval_mode = "AUTO"` (default `"MANUAL"`).

**Endpoints** (owner-only; normal envelope; 404 for another user's location):

| Method | Path | Body | Notes |
|---|---|---|---|
| GET | `/gmb/locations/{id}/automation/posts` | — | `{gmb_location_id, post_mode, effective_post_mode, feature_enabled, automation_status, post_automation_consent, current_post_consent_text_version}` |
| PUT | `/gmb/locations/{id}/automation/posts` | `{post_mode: "APPROVAL_REQUIRED"\|"AUTO_SERIES"}` | `AUTO_SERIES` → `409` unless automation is enabled and consent is active. `APPROVAL_REQUIRED` returns pending auto-approved posts to the owner. 20/60s |
| POST | `…/automation/posts/consent` | `{consent_text_version}` | must equal `current_post_consent_text_version` (else `422`); `409` if one is already active or automation is disabled; sets `post_mode = AUTO_SERIES`. 20/60s |
| POST | `…/automation/posts/consent/revoke` | — | sets `revoked_at` (history kept), `post_mode = APPROVAL_REQUIRED`, withdraws pending auto approvals; `404` when none is active (repeat-safe). 20/60s |

`post_automation_consent` = `{granted_at, granted_by_user_id, consent_text_version, revoked_at, revoked_by_user_id}` or `null`. This consent is **separate** from the reply consent (§27.2); the existing `GET/PUT /gmb/locations/{id}/automation` response is unchanged. `effective_post_mode` is what actually applies now — show it, never compute it client-side.

**Series** (`/gmb/post-series`): create/update accept `approval_mode` (`"MANUAL"`/`"AUTO"`; `AUTO` → `409` without an active post consent) and every series response includes it. Switching a series to `MANUAL` returns its pending auto-approved posts to the owner.

**Posts** (additive, read-only): `approved_by` (`"OWNER"` \| `"AUTOMATION_RULE"` \| `null` for older approvals) and `automation_hold_reason` — why the system did not approve, or withdrew, a series draft:

| Code | Meaning |
|---|---|
| `AUTOMATION_DISABLED` / `AUTOMATION_NOT_ENABLED` | feature flag / kill switch off, or location post mode is approval-required |
| `CONSENT_UNAVAILABLE` / `CONSENT_REVOKED` | no active current consent / consent revoked after approval |
| `SERIES_MANUAL` | series switched to MANUAL after approval |
| `UNVALIDATED_SOURCE` | not produced by the validated AI pipeline |
| `DRAFT_EDITED` / `CTA_INVALID` / `CONTENT_INVALID` / `PROMPT_INJECTION` | stricter automation checks failed |
| `IMAGE_UNAVAILABLE` / `IMAGE_NOT_PUBLISHABLE` | image mode on and the image failed / is not publishable (text-only is never chosen for the owner) |

A held or withdrawn draft is an ordinary `GENERATED` draft: the owner edits/approves it exactly as today. A schedule of an auto-approved post that reaches its time after consent was revoked or automation turned off fails with schedule `failure_reason` `CONSENT_REVOKED` / `AUTOMATION_DISABLED` and **nothing is sent to Google**; that occurrence becomes `FAILED` but, like a withdrawal before fire time, it is an administrative action and **never counts toward the series failure breaker**. `PUBLISH_FAILED` / `PUBLISH_UNKNOWN` are never retried automatically and still count toward the breaker (unchanged).

**Not built:** auto-publish of one-time or non-series posts, a configurable image policy, OFFER/EVENT. The frontend UI is implemented in the frontend repository but not deployed — see §27.18.1.

#### 27.18.1 Frontend implementation (FRONTEND-12H-2) — implemented in the frontend repository, NOT deployed to production

The Sendlo web app implements the contract above (frontend repo: `src/api/gmb.ts`, `src/hooks/gmb/useGmbPostAutomation.ts`, `src/lib/gmbPostAutomation.ts`, `src/components/gmb/post-automation-status.tsx`). It is not enabled for owners until the frontend is deployed.

- **Location page:** a separate card, **"Automatic approval of recurring posts"**. The review-reply consent card is now titled **"Automatic review replies"** (its behavior is unchanged).
- **Eligibility is backend-authoritative.** "ON" is shown only when `effective_post_mode === "AUTO_SERIES"`. Enable paths are offered only when `feature_enabled` is true and `automation_status` is `AUTOMATION_ENABLED`; revoke / turn-off are always offered. The browser never reads the deployment flag.
- **Grant:** a dialog shows the consent wording plus the response's own `current_post_consent_text_version`; the owner must tick an acknowledgement before confirming; exactly that version is sent. An unrevoked consent with an outdated version is shown as paused (revoke, then agree again).
- **Revoke / turn off:** a confirmation states that pending automatically approved posts are cancelled and return for review, and that published posts are unaffected.
- **No optimistic state:** each mutation writes the server's response into the cache; on any failure the post-automation state is re-read. 409/422/404 messages from these endpoints map to fixed copy.
- **Refresh after grant / revoke / mode change / a series `approval_mode` change:** the location's post list pages, every post detail (schedules are embedded in posts), the location's series list pages, and every series detail and occurrence page are invalidated and re-read — the client never guesses which objects the server changed. The card also re-reads itself (and those posts/series when automation was switched off) when the cached review-reply `status` changes, so the `AUTOMATION_DISABLED` kill switch is reflected without changing the reply settings request.
- **Series form:** "Approve posts in this series automatically" (default off). Turning it on is possible only while the backend reports an active, current consent; turning it off is always possible. A warning explains that future posts in the series publish at their scheduled times without manual approval when they pass the automatic checks. `approval_mode` is sent only for AUTO on create and only when it changes on update. A consent 409 shows its own message (not the version-conflict message). Series detail shows an "Approval" row.
- **Posts:** an **"Auto-approved"** badge (next to the real status, never instead of it) when `approved_by === "AUTOMATION_RULE"`; **"Held for your review"** with a mapped explanation for each `automation_hold_reason` while the post is still a draft; unknown future codes show a generic sentence.

### 27.19 GMB-12I-1 — resolving a PUBLISH_UNKNOWN post ("Check Google")

A PUBLISH_UNKNOWN post's create outcome was ambiguous (timeout, connection reset, unclassified 5xx/409, malformed or foreign response, or a crash after the create was sent). It never has a Google resource id, and Google has no idempotency key. Sendlo **never retries the create automatically** and runs **no background reconciliation**; the owner resolves it explicitly.

**`POST /gmb/posts/{id}/verify-publication`** (no body; owner only; PUBLISH_UNKNOWN only; 5/60s)
- Refused with `409` + `errors[0].reason`: `NOT_PUBLISH_UNKNOWN`, `NO_PUBLISH_ATTEMPT_TIME`, or `TOO_EARLY` (until 5 minutes after the publish attempt — Google may still be processing). Another post operation in progress → `409`. Another user's post → `404`.
- Read-only on Google: lists the location's posts (bounded) and applies ONE deterministic predicate — no normalisation, no similarity, never "first/newest/closest". A post counts only if it is a Local Post of this location, `topicType == STANDARD`, `state` is LIVE or PROCESSING, its summary equals the approved text **exactly**, its `createTime` is within [attempt − 2 min, attempt + 5 min], its call-to-action equals the approved one (absent when none), its media is empty or (for an image post) exactly one photo, and it is not already linked to another Sendlo post.
- `200` with `data = {outcome, reason, workflow_status, post}`:

| `outcome` | Meaning | Post afterwards |
|---|---|---|
| `FOUND_LINKED` | exactly one match, confirmed by a fresh GET | `PUBLISHED`; linked (expiry = Google createTime + 30 days); Update/Unpublish on Google (§27.17) become available |
| `FOUND_EXPIRED` | exactly one match, but older than the 30-day link limit | `PUBLISHED`; not linked |
| `NOT_FOUND` | no match | unchanged (`PUBLISH_UNKNOWN`) |
| `AMBIGUOUS` | two or more matches (or the match is linked elsewhere) | unchanged — needs manual review |
| `FAILED` | Google error or an incomplete scan; `reason` is a classified code | unchanged |

**`POST /gmb/posts/{id}/mark-not-published`** (`{"confirm": true}`; owner only; 5/60s)
- Allowed only while the latest completed check is a `NOT_FOUND` from the last 10 minutes (`409` `NO_RECENT_NOT_FOUND` otherwise; `422` `CONFIRMATION_REQUIRED` without `confirm: true`).
- Moves the post to `PUBLISH_FAILED` and clears the attempt marker; the existing "Retry Publish" then creates a **new** Google post. It never publishes by itself.

**`GET /gmb/posts/{id}`** adds `publication_check: {outcome, reason, checked_at, can_mark_not_published} | null` for PUBLISH_UNKNOWN posts. Show "Mark as not published" only when `can_mark_not_published` is true. The Google resource id is never returned anywhere.

Every check and decision is recorded server-side in `gmb_post_google_actions` (`VERIFY_PUBLICATION`, `MARK_NOT_PUBLISHED`). Schedules and series occurrences that ended UNKNOWN stay UNKNOWN (they are not reopened or rescheduled); series breaker behavior is unchanged.

**Frontend (implemented in the frontend repository, not deployed):** a "Check Google" button inside the PUBLISH_UNKNOWN warning, fixed messages per outcome, and a confirmation-gated "Mark as not published" stating that publishing again creates a new Google post and not to confirm if unsure. No retry button is shown from PUBLISH_UNKNOWN.


### 27.20 GMB-AUDIT-1 — GMB Deep Audit (backend-only; no frontend yet)

Architecture, check catalogue, scoring and retention: see [`GMB_AUDIT_ARCHITECTURE.md`](GMB_AUDIT_ARCHITECTURE.md). All endpoints are authenticated and use the standard envelope. The frontend never submits Google profile data — only the id of an already-discovered location.

| Method | Path | Rate limit | Success |
|---|---|---|---|
| POST | `/gmb/audits` body `{"location_id": "<uuid>"}` (any other field → 422) | 5/60s per client IP (`gmb-audit-create`) | **202**, `data` = audit + `created: true\|false` |
| GET | `/gmb/audits/{audit_id}` | — | 200, `data` = audit |
| GET | `/gmb/audits/{audit_id}/findings?domain=&outcome=` | — | 200, `data` = `{audit_id, status, count, findings[]}` |

**POST behavior**

- Works for any connected, discovered location. The location does **not** need to be enabled for automation.
- While an audit for the location is still running, POST returns that same audit with `created: false`, never a second run.
- Errors:
  - **404**: unknown location, or a location owned by another user.
  - **409** with `errors[0].code` = `ACCOUNT_DISCONNECTED` (reconnect Google) or `LOCATION_CONTENT_EXPIRED` (re-open the locations list to refresh).

**Polling**

- `GET /gmb/audits/{id}` until `is_terminal: true`.
- `status` moves `QUEUED → COLLECTING → ANALYZING → AI_ANALYZING`, then ends `COMPLETED | PARTIAL | FAILED`.
- `progress_pct` is a coarse indicator.
- `PARTIAL` is a full, usable result where at least one Google source failed or is unavailable. Show `result.source_status` and the domains marked `INSUFFICIENT_DATA`; never show 0 for them. Performance is `UNAVAILABLE` until the Performance API is enabled server-side, so expect `PARTIAL` today.
- `FAILED` comes with a `failure_reason`: `location_unavailable`, `account_disconnected`, `google_auth_failed`, `no_google_data`, `internal_error`, `max_attempts_exceeded` or `ownership_changed` (Task 9B: the audit was requested by the Google account's previous Sendlo user; it ran nothing).

**Audit object fields**

- `id`, `location_id`, `audit_type` (`GMB`), `status`, `progress_pct`, `is_terminal`, `failure_reason`, `attempt_count`, `engine_version`, `catalog_version`, `created_at`, `started_at`, `completed_at`.
- `result` (null until finished):
  - `overall_score` (0–100 or null = insufficient data), `overall_band` (`EXCELLENT|GOOD|NEEDS_ATTENTION|POOR|ACTION_REQUIRED|INSUFFICIENT_DATA`)
  - `action_required`, `risk_gate` (`NONE|HIGH|CRITICAL`)
  - `coverage_pct`, `confidence`, `confidence_label`
  - `domain_scores` (per domain: `label, weight, status SCORED|INSUFFICIENT_DATA, score, coverage, confidence, counts`; `RISK` is `status: GATE` with `gate` and `failed_checks`)
  - `source_status`, `finding_counts`
- `business` (`name, primary_category, locality, early_stage_profile`) and `analysis` (the AI or template narrative, see the architecture doc §6). Both are present **only while `evidence_available` is true**.
- `analysis_source` (`AI|TEMPLATE`), `evidence_expires_at`, `result_expires_at`, `disclaimer`.
- GMB-AUDIT-2 (additive, optional — absent/null on older audits, when the source was unavailable, and once evidence expired):
  - `performance`: `{granularity: "WEEK", data_through, history_from, series[], weeks: [{week_start, week_end, search_impressions, maps_impressions, calls, website_clicks, direction_requests, bookings}]}`. A `null` week value means no data — never render it as 0.
  - `search_keywords`: `{granularity: "MONTH_RANGE", current: {months: {from_month, to_month}, terms_reported, more_terms_not_collected, top: [{keyword, impressions, below_threshold, threshold}]}, previous: {...} | null}`. `impressions` is null when Google reports only "below `threshold`".
  - New `source_status` keys `VERIFICATION`, `ACTION_LINKS`; new finding areas `ACTIONS`, `SEARCH_TERMS`, `VERIFICATION`; keyword checks moved to `LOCAL_RELEVANCE` (`KWD_*`); Performance trend checks are `OBSERVED` with `direction` and period values.

**Finding fields**

- `finding_id`, `audit_id`, `check_id`, `rule_version`, `outcome` (`PASS|PARTIAL|FAIL|UNKNOWN|NA|OBSERVED`), `severity` (`CRITICAL|HIGH|MEDIUM|LOW|INFO`), `impact_area`, `area`, `title`, `current_state`, `recommendation`, `confidence`, `source[]`.
- `sendlo_action` (`{key, type: SENDLO_AVAILABLE|SENDLO_FUTURE, feature, label}` or null).
- `created_at`.
- `evidence` (`{detail, values}` or **null once expired**).

**Rendering rules**

- Display `UNKNOWN` as "not evaluated (data unavailable)" — the web app now says "We couldn't check this" (GMB-AUDIT-UX-2.1).
- Display `OBSERVED` as an informational note. It is never a failure, e.g. "0 reviews" on a new profile.
- GMB-AUDIT-UX-2.1 (display only, no contract change): the web app and PDF show plain-English titles, next steps and status words ("Looks good", "Needs fixing", "Partly met", "We couldn't check this", "Doesn't apply to you", "For your information") from a display-copy file keyed by `check_id`; `title`, `recommendation` and `current_state` in the API are unchanged. A client without the copy file keeps working with the API text. Other clients (e.g. mobile) can adopt the same file: `gmb-service/app/services/audit/display_copy.json`.
- `evidence.detail` is free text for people, never for parsing. Audits run after GMB-AUDIT-UX-2.1 word some detail lines more plainly (e.g. "Latest owner photo 214 days ago" → "Your newest photo was added 214 days ago"); every number, `values` field and outcome is unchanged, and stored audits keep their original lines.

**Retention**

- Evidence (Google values and the narrative) is kept at most 30 days.
- Results currently also expire after 30 days (`result_expires_at`), pending a legal/product decision. Do not promise long-term audit history.

**Language**

- Never present the score as a Google ranking. Always show the returned `disclaimer`.

### 27.21 GMB-AUDIT-4 — Audit history & PDF reports (additive)

Both endpoints are authenticated. Ownership is resolved server-side from the JWT; the client never sends a tenant/user id. Neither endpoint calls Google or an AI provider, and nothing is recalculated: everything comes from the stored audit row.

| Method | Path | Rate limit | Success |
|---|---|---|---|
| GET | `/gmb/audits?location_id=&status=&page=1&page_size=20` | — | 200, `data` = history items, `metadata.page/page_size/total` |
| GET | `/gmb/audits/{audit_id}/report.pdf` | 20/60s per client IP (`gmb-audit-report`) | 200 `application/pdf` (binary, `Content-Disposition: attachment; filename="sendlo-gmb-audit-YYYY-MM-DD.pdf"`, `Cache-Control: no-store`) |

**History**

- Newest first (`created_at`, then `id`). `page` ≥ 1, `page_size` 1–50 (default 20). Both filters are optional.
- `status` must be one of `QUEUED|COLLECTING|ANALYZING|AI_ANALYZING|COMPLETED|PARTIAL|FAILED`; anything else → **422** `INVALID_STATUS`.
- A foreign or unknown `location_id` returns an empty page, not an error. Audits whose `result_expires_at` has passed are never listed.
- Item fields: `id, location_id, location_name, location_name_available, status, is_terminal, failure_reason, created_at, completed_at, overall_score, overall_band, risk_gate, coverage_pct, confidence_label, analysis_source, evidence_available, report_available, result_expires_at`.
  - Score fields are the stored values, or `null` when the audit has no result (running/failed) or the score was insufficient data. **Never render null as 0.**
  - `location_name` is the name stored with the audit while its evidence is retained, otherwise the location's current name while Google Content is retained, otherwise `null` with `location_name_available: false`.
  - `report_available` is true only for a finished `COMPLETED`/`PARTIAL` audit with a stored result. Show the PDF action only then.

**PDF report**

- Errors use the JSON envelope (not a PDF): **404** unknown, foreign or expired audit; **409** `AUDIT_NOT_FINISHED` (still running) or `REPORT_NOT_AVAILABLE` (failed, no result); **429** rate limited; **500** `REPORT_GENERATION_FAILED`.
- Contents, in this order (GMB-AUDIT-UX-2, a report laid out for reading and printing):
  1. **At a glance** (page 1): business name (when retained), completion date (UTC, labelled e.g. `11 Oct 2026, 11:45 UTC`), status, a health dial with the stored score and band (or "Not enough data to score" — never 0) and, when the risk gate caps the score, a mark at the cap with the capping check named; the stored result breakdown; the three things to fix first (the analysis's priorities in stored order, else the top issues); a map of every area with one mark per check; "Already working well" beside the 30-day plan; how the score works, coverage/confidence and limited sources.
  2. **What to improve**: the top three as cards (what we found, why it matters only when the AI analysis or the catalogue gives a reason, next step), then every other failed or partly met check grouped by area and priority, in the audit's order.
  3. The written summary, labelled AI or as the audit's own summary.
  4. **Every check, area by area** with its actual result; each area's banner repeats on a continued page.
  5. What we checked (every source and its state), then the disclaimer, word for word.
- Every status has its own shape and fill as well as colour, and its words next to it, so the report reads in grayscale. AI-written text is marked "AI".
- Wording (GMB-AUDIT-UX-2.1): titles, next steps, status words, area names and labels come from Sendlo's display copy (`gmb-service/app/services/audit/display_copy.json`, the same file as the web app's `src/lib/gmb-audit-copy.json`), applied when the report is drawn — the API values and stored audits are unchanged, and a check without copy shows its stored text. Check ids appear only as a cross-reference.
- The PDF contains no internal ids or tokens.
- The written analysis is included only while evidence is retained. It is re-checked against Sendlo's current accuracy rules: failing statements are withheld (never rewritten) and the report says how many.
- Generated on request and never stored; no retention change.
- Text: Latin, Greek, Cyrillic and Devanagari (Hindi, Marathi, ...) render correctly. Other scripts appear as U+FFFD, with a note in the report. The `filename` date is the UTC date of `completed_at` (falling back to `created_at`); a client that names the file itself should use the UTC date too (`toISOString().slice(0, 10)`).

### 27.22 GMB-AUDIT-5 — Action Center & recurring audits (additive)

Full contract, matching and retention rules: [`GMB_AUDIT_ARCHITECTURE.md`](GMB_AUDIT_ARCHITECTURE.md) §12. All
endpoints are authenticated, owner-scoped from the token, and never call Google or AI.

**Actions**

- `GET /gmb/actions?location_id=&view=&page=&page_size=` (default view `open`) and `GET /gmb/actions/summary?location_id=`.
- Each item has these fields:
  - identity and catalogue text: `id`, `location_id`, `check_id`, `severity`, `impact_area`, `area`, `title`,
    `recommendation`, `sendlo_action`, `last_outcome`;
  - owner lifecycle: `status`, `status_changed_at`, `completed_at`, `dismissed_at`, `dismiss_reason`;
  - audit verification: `verification`, `verified_at`, `verified_by_audit_id`;
  - history: `first_detected_at`, `last_detected_at`, `times_detected`;
  - `source {audit_id, finding_id, audit_available, first_audit_id, first_finding_id}`;
  - `expires_at`, `version`;
  - `fix` (GMB-AUTOFIX-P1, additive; see §27.26).
- `PATCH /gmb/actions/{id}` with `{status, dismiss_reason?, expected_version?}`; same status is a no-op. Allowed moves:
  - OPEN → IN_PROGRESS / COMPLETED / DISMISSED;
  - IN_PROGRESS → OPEN / COMPLETED / DISMISSED;
  - COMPLETED → OPEN;
  - DISMISSED → OPEN.
- Dismiss reasons: `NOT_APPLICABLE`, `ALREADY_HANDLED`, `NOT_A_PRIORITY`.
- **Show `status` and `verification` separately:** "Marked done" is not "Fixed". Only `VERIFIED_FIXED` means a later
  audit confirmed the fix, and such an action is read-only (409 `ACTION_VERIFIED_FIXED`).
- `source.audit_id` is null once that audit expired (30 days). Say so rather than linking.

**Recurring audits**

- `GET /gmb/audit-schedules/options` returns `{schedules_enabled, intervals[{interval_weeks, estimated_runs_per_month}],
  weekdays, uses_ai, max_schedules}`. When `schedules_enabled` is false, don't offer set-up.
- `GET /gmb/locations/{id}/audit-schedule` returns the schedule or `data: null`.
- `POST` the same path with `{interval_weeks: 1|2|4, weekday: "MON".."SUN", local_time: "HH:MM", time_zone: IANA}`
  returns **201**.
- `PUT /gmb/audit-schedules/{id}` takes the same body plus `expected_version?`. `POST …/pause` and `POST …/resume`
  change state. `DELETE` cancels; the schedule is then gone from the location GET.
- Schedule fields:
  - `status`, `paused_reason`, `interval_weeks`, `weekday`, `local_time`, `time_zone`;
  - next run: `next_run_at` (UTC), `next_run_local` (local "YYYY-MM-DDTHH:MM"), `next_run_utc_offset`;
  - last run: `last_run_at`, `last_run_status` (QUEUED | COMPLETED | PARTIAL | FAILED | SKIPPED | WITHDRAWN),
    `last_run_reason`, `last_audit_id`;
  - `consecutive_failures`, `runs_queued`, `usage {estimated_runs_per_month, uses_ai}`, `schedules_enabled`, `version`.
- Show the next run from `next_run_local` + `time_zone`. Never re-convert it to the browser's zone.
- Audit history items and audits gain optional `triggered_by: "OWNER" | "SCHEDULE"`.


### 27.23 POST-SAFE-1 — a failed publish that may have left a Google post (additive)

A `PUBLISH_FAILED` post is one of two very different cases, and until now a client could not tell them apart:

| Case | What happened | Stored Google link | Edit then publish |
|---|---|---|---|
| Google rejected the request (403, invalid field, rate limit…) | Nothing was created on Google | none | safe — creates the one and only post |
| Google created a post but its content didn't confirm (`REJECTED`, different `summary`, CTA mismatch) | A post **may be live** on Google | kept (internal) | **duplicate** — `edit()`/`restore()` clear the link, so the next publish creates a second post |

Changes:

- **`GmbPostResponse.google_post_may_exist: bool`** (computed, read-only, on every post endpoint): `true` iff `workflow_status == "PUBLISH_FAILED"` and a Google resource id is stored. The id itself stays hidden.
- **`PUT /gmb/posts/{id}`** and **`POST /gmb/posts/{id}/discard`** now answer **`409`** with `errors[0].reason == "GOOGLE_POST_MAY_EXIST"` while that flag is true, and change nothing (the stored link is kept). Discard is included because discard → restore clears the link just like edit.
- **Retry is unchanged and safe:** `POST /gmb/posts/{id}/publish` on such a post reconciles against the stored id (one `GET`) and never creates; it becomes `PUBLISHED` if Google's copy matches the approved text, else stays `PUBLISH_FAILED`.

Client rule: when `google_post_may_exist` is `true`, offer only "Try again" (publish the approved text) and point the owner to their Google profile; do not offer Edit or Discard. A deliberate "remove the Google copy, then edit" path is a later phase. Tests: `tests/test_gmb_post_publishing_service.py` (POST-SAFE-1 block) and `test_failed_post_with_google_copy_refuses_edit_and_discard_over_http`.

### 27.24 GMB-C2 — series occurrences: generation state, stable post ↔ slot identity, slot state on posts (additive)

All changes are additive response fields (no migration: every value comes from existing columns) plus two consistency fixes. Older clients are unaffected.

**C2-1 — `GET /gmb/post-series/{id}/occurrences` items gain:**

| Field | Type | Meaning |
|---|---|---|
| `generation_attempts` | int | Generation tries already made for this slot (incremented when a worker claims it, so while a retry waits it counts tries **used** — show "1 of 3 tries used", not "Attempt 1 of 3") |
| `generation_claimed_at` | datetime \| null | When the current worker claim was taken (a stale-claim takeover refreshes it) |
| `next_generation_at` | datetime \| null | Earliest time a failed try is retried |
| `generation_max_attempts` | int (computed) | `GMB_POST_SERIES_GENERATION_MAX_ATTEMPTS` |
| `generation_state` | string \| null (computed) | See below; `null` for every status except `PENDING_GENERATION` / `GENERATING` |

`generation_state` (`app/services/series_generation_state.py`), using the deployment's real `GMB_POST_SERIES_CLAIM_TTL_SECONDS` — the same TTL the worker's stale-claim recovery uses:

| Value | When |
|---|---|
| `queued` | `PENDING_GENERATION`, no future `next_generation_at` — waiting for a worker (concurrency limits, the awaiting-approval back-pressure, or a worker that isn't running are not persisted, so they are not distinguished) |
| `retry_scheduled` | `PENDING_GENERATION` with `next_generation_at` in the future |
| `running` | `GENERATING`, claimed at most the TTL ago |
| `stale` | `GENERATING`, claimed more than the TTL ago: the claim belongs to a dead worker; the next worker pass takes it over and links the draft it already wrote, re-queues the slot, or fails it after the attempt limit. **Not a failure.** |
| `unknown` | `GENERATING` without a claim time (inconsistent) — don't guess |

The claim token is never exposed. Clients must treat any other value as unknown.

**Clocks (C2.1).** `generation_claimed_at` and `next_generation_at` are stamped on the **database** clock (`now()` / `db_now()`), and the worker's stale-claim recovery (`generation_claimed_at < now() - ttl`) and retry selection (`next_generation_at <= now()`) also use the database clock. `generation_state` is computed when the response is serialized, against the **API server's** clock (`utcnow()`). Clock skew between the two only shifts the moment a claim first reads `stale` (or a retry reads `queued`) relative to what the worker actually does — the cautious "taking longer" label may appear slightly early or late. It never makes a slot fail, and the worker's own decisions use the database clock alone.

**C2-2 — stable post ↔ slot identity.** `GmbPostResponse.series_occurrence_id` (UUID \| null) is the slot a draft was written for, written in the SAME commit as the draft — so it exists before the worker links the slot to the post. Post → slot lookups (`series` on every post endpoint, and discard's slot handling) now match by either link: the slot's `post_id` or the draft's `series_occurrence_id` (they always agree; the slot's own link wins). At most one `SUCCEEDED` draft per occurrence is still enforced by `uq_gmb_post_attempts_series_occurrence_succeeded`. Client rule: a slot row is the same work as any post whose `series_occurrence_id` (or `series.occurrence_id`) equals the slot's `id` — show the post, not the slot.

**C2-3 — `series` on a post gains the slot's state**, loaded in the same single query (no N+1): `status`, `failure_reason`, `scheduled_local`, `scheduled_for`, `time_zone`, and `series_status` (the parent series: `ACTIVE | PAUSED | COMPLETED | CANCELLED`). A client can tell whether the series will still schedule a draft without reading occurrences: `EXPIRED` / `SKIPPED` / `CANCELLED` slots never will; a `CANCELLED` slot with `failure_reason: "SERIES_PAUSED"` can only come back while `series_status` is `PAUSED` and `scheduled_for` is more than the generation lead (`GMB_POST_SERIES_MIN_GENERATION_LEAD_SECONDS`) away.

**B1 — discard vs. pause/resume.** Discarding a series draft gives up its slot: besides `AWAITING_APPROVAL` / `SCHEDULED`, a slot found through the draft's `series_occurrence_id` that is still `PENDING_GENERATION` / `GENERATING` is now skipped too (`OWNER_SKIPPED`), so the worker can't link the discarded draft. A slot already cancelled by a pause stays cancelled on resume when its draft (by either link) is `DISCARDED` (`revive_paused`), instead of coming back pointing at the discarded post and then expiring into the `NO_APPROVALS` breaker. No new state or transition.

What restore brings back (C2.1 wording): discarded while the series is **active**, the slot is skipped, so restore returns the draft only — the date never comes back. Discarded while the series is **paused**, the pause-cancelled slot is left as it is; the check above runs at resume time, so:
- restored **before** resume, the draft is no longer `DISCARDED`, and resume revives the slot like any other paused slot (only if `scheduled_for` is still more than the generation lead away). A slot the draft was already linked to returns as `AWAITING_APPROVAL` with that draft. A never-linked slot returns as `PENDING_GENERATION`, and the worker links the restored draft (`draft_for_occurrence`) instead of writing a new one. Either way the draft must be approved again, exactly as after any resume;
- restored **after** resume, the slot stays `CANCELLED` and restore returns the draft only.

Tests: `tests/test_gmb_post_series_c2.py` (state, identity, B1 at the repository/service level); `tests/test_gmb_post_series_c2_http.py` (C2.1: `GET /gmb/posts/{id}` and the occurrences endpoint over HTTP, and the lost-link-CAS → discard → resume / restore-before-resume sequences); `test_approve_endpoint_triggers_the_schedule_hook` asserts the extended `series` reference.

### 27.25 GMB-PHOTOS-1 — owner business photos, bulk upload to the location's Google photos (backend-only; no frontend yet)

Behind `GMB_LOCATION_PHOTOS_ENABLED` (default **off** → upload, retry, Google delete and sync return `409` reason `FEATURE_DISABLED`; listing, preview and local delete still work). Every route is owner-scoped: an unknown or foreign location/photo is `404`. Rate limits below are counted **per client IP address**, not per authenticated user (the shared `build_rate_limit_dependency` keys on the client IP); exceeding one is `429`. Photos are uploaded to Google **from bytes** by `gmb-location-photo-worker` — never from a public URL — so the request only validates, stores privately and queues.

| Method | Path | Purpose | Rate limit | Success |
|---|---|---|---|---|
| POST | `/gmb/locations/{location_id}/photos` | Bulk upload (multipart) | `GMB_LOCATION_PHOTO_UPLOAD_RATE_LIMIT_PER_HOUR`/h per client IP address (`gmb-photo-upload`) | `202` |
| GET | `/gmb/locations/{location_id}/photo-batches/{batch_id}` | One upload's per-file results + current progress | — | `200` |
| GET | `/gmb/locations/{location_id}/photos?status=&page=&page_size=` | Photos uploaded through Sendlo, newest first | — | `200` (paginated) |
| GET | `/gmb/locations/{location_id}/photos/{photo_id}/image` | Owner-only preview (raw `image/jpeg`, `Cache-Control: private, no-store`) | — | `200` / `404` once the private copy is gone |
| POST | `/gmb/locations/{location_id}/photos/{photo_id}/retry` | Re-queue a failed upload; body `{"accept_duplicate_risk": true}` required for `UNKNOWN` | 30/60s | `200` |
| DELETE | `/gmb/locations/{location_id}/photos/{photo_id}?keep_on_google=false` | Delete Sendlo's record + private copy only (never Google) | 30/60s | `200` `{private_copy_deleted}` |
| DELETE | `/gmb/locations/{location_id}/photos/{photo_id}/google` | Delete the photo from Google; body `{"confirm": true}` | 10/60s | `200` (repeat = no-op) |
| POST | `/gmb/locations/{location_id}/photos/sync` | Read-only check: Sendlo photos Google confirms gone (`media.get` 404) → `REMOVED` | 5/60s | `200` `{checked, still_on_google, removed, not_checked, google_media_total}` |

**Upload request.** `multipart/form-data`: one or more `files` parts (≤ `GMB_LOCATION_PHOTO_MAX_FILES_PER_BATCH`, default 10) and optional `category` — one of `ADDITIONAL` (default), `EXTERIOR`, `INTERIOR`, `PRODUCT`, `AT_WORK`, `FOOD_AND_DRINK`, `MENU`, `COMMON_AREA`, `ROOMS`, `TEAMS` (`COVER`/`PROFILE` are single-slot replacements and are not offered for bulk upload). Optional `Idempotency-Key` header (same rules as series creation): a resend with the same files returns the original batch with `Idempotent-Replayed: true`; the same key with other files is `409 IDEMPOTENCY_KEY_MISMATCH`. **Nginx caps one request body at 20 MB** — send larger sets as several requests (each its own batch and key).

Per file: JPEG, PNG or WEBP; ≤ 15 MB raw; short edge ≥ 250 px. Every accepted file is decoded and re-encoded to a metadata-free JPEG (EXIF/GPS removed, orientation applied, transparency flattened onto white, long edge ≤ 3072 px, 10 KB–5 MB — Google's limits). One bad file never fails the others. Rejection `reason`s: `empty`, `too_large_file`, `markup_not_image`, `not_an_image`, `corrupt_image`, `unsupported_format`, `too_small`, `too_large_dimensions`, `too_many_pixels`, `too_complex`, `too_little_detail`, `duplicate` (same file already queued, uploading, possibly on Google (`UNKNOWN`) or published for this location, or twice in one request; a `FAILED` or `REMOVED` photo doesn't count, so its file can be uploaded again as a new photo), `storage_unavailable`. Each comes with an owner-facing `message`.

```json
{"batch_id": "…", "location_id": "…", "category": "INTERIOR", "file_count": 3, "created_at": "…", "replayed": false,
 "accepted": [{"id": "…", "batch_index": 0, "status": "QUEUED", "filename": "front.jpg", "width": 3072, "height": 2304,
               "size_bytes": 812345, "category": "INTERIOR", "failure_reason": null, "can_retry": false,
               "can_delete_from_google": false, "may_be_on_google": false, "has_local_copy": true, "…": "…"}],
 "rejected": [{"index": 2, "filename": "logo.svg", "reason": "markup_not_image", "message": "The file is not a valid image"}],
 "progress": {"queued": 1, "uploading": 0, "published": 0, "failed": 0, "unknown": 0, "removed": 0,
              "accepted": 1, "rejected": 1, "done": false}}
```

**Photo `status`.** `QUEUED` → `UPLOADING` → `PUBLISHED`; or `FAILED` (`failure_retryable` says whether **Retry** applies; `GOOGLE_REJECTED`, `LOCAL_COPY_MISSING`, `LOCAL_COPY_UNUSABLE` and `OWNERSHIP_CHANGED` are permanent; `STORAGE_UNAVAILABLE` (Sendlo's own photo store couldn't be read) is first retried automatically, like a Google outage); or `UNKNOWN` — Google may or may not have added the photo (the request timed out after it was sent). `UNKNOWN` is never retried automatically, because Google offers no way to make that call idempotent: show "check your Google profile first", and only offer **Retry anyway** (`accept_duplicate_risk: true`) after the owner confirms it is not there. `REMOVED` = deleted from Google through Sendlo (`removal_source: OWNER`) or found missing by **Sync** (`SYNC`). Poll the batch (e.g. every 5–10 s while `progress.done` is false) or the list.

**Deleting.** `DELETE …/photos/{id}` removes only Sendlo's copy and is refused with `409 PHOTO_ON_GOOGLE` for a `PUBLISHED`/`UNKNOWN` photo unless `keep_on_google=true` (after which Sendlo can no longer remove it from Google), and with `409 PHOTO_UPLOADING` while uploading. `DELETE …/photos/{id}/google` needs `{"confirm": true}` (`422 CONFIRMATION_REQUIRED`), works only while `can_delete_from_google` is true, and reports Google errors as `502` with a `reason` (`GOOGLE_PERMISSION_DENIED`, `GOOGLE_AUTH_FAILED`, `GOOGLE_RATE_LIMITED`, `GOOGLE_UNAVAILABLE`, `LOCATION_UNAVAILABLE`) — except a dead Google authorization (`invalid_grant`), which is `409` `GOOGLE_AUTH_FAILED` (reconnect required; see §16). Sendlo keeps a published photo's Google reference for 30 days (Business Profile API Content policy); after that `can_delete_from_google` is false (`409 GOOGLE_REFERENCE_EXPIRED`) and the photo must be removed in Google Business Profile directly. Sendlo's private copy is deleted `GMB_LOCATION_PHOTO_LOCAL_RETENTION_DAYS` (30) after publication/removal (`has_local_copy` becomes false; preview `404`).

Never returned: storage keys, Google media resource names or URLs, OAuth details. Other `409` reasons: `LOCATION_NOT_READY` (location not enabled/synced with Google), `ACCOUNT_DISCONNECTED`, `NOT_RETRYABLE`, `DUPLICATE_RISK_NOT_ACCEPTED`, `LOCAL_COPY_MISSING`, `DUPLICATE` (retry of a failed photo whose file was uploaded again since), `OWNERSHIP_CHANGED` (retry of a photo added by the Google account's previous Sendlo owner), `NOT_ON_GOOGLE`, `LOCATION_MISMATCH`, `LIST_INCOMPLETE` (sync could not read every page; nothing changed).

**Sync semantics.** A photo is marked `REMOVED` only when Google's `media.get` for that exact item returns 404 — never because it is missing from the media list alone (Google documents no consistency guarantee for that list). Photos published in the last 10 minutes are not judged (`not_checked`). Any inconclusive Google answer (timeout, 401/403, 429, 5xx, an unexpected item) aborts the whole sync with `502` and a `reason`, and nothing is changed. Removals are applied in one transaction, only to photos still in the state the sync started from.

**Local delete result.** `private_copy_deleted: false` means the record was removed but the stored file could not be confirmed deleted; it is logged for operators (`gmb_photo.orphaned_private_copy`) and needs no owner action.

Tests: `tests/test_gmb_location_photo_api.py`, `tests/test_gmb_location_photo_worker.py`, `tests/test_gmb_location_photo_normalizer.py`, `tests/test_gmb_location_media_client.py`, `tests/test_gmb_location_photo_boundary.py`, `tests/test_gmb_location_photo_storage_integration.py` (real MinIO, env-gated), `tests/test_gmb_location_photos_migration.py` (env-gated).

### 27.26 GMB-AUTOFIX-P1 — where to fix each Action Center item (additive)

Backend-only rules: [`GMB_AUDIT_ARCHITECTURE.md`](GMB_AUDIT_ARCHITECTURE.md) §12 "Fix guidance". No endpoint was
added, and nothing here calls Google or AI.

**New field on every action** (`GET /gmb/actions`, `GET/PATCH /gmb/actions/{id}`):

```json
"fix": {
  "mode": "GUIDED_EXISTING" | "MANUAL_OUTSIDE" | "NONE",
  "workflow": {"key": "REVIEW_REPLIES", "label": "Reply to reviews in Sendlo", "available": true} | null,
  "manual": {"key": "DESCRIPTION", "url": "https://business.google.com/", "steps": ["…", "…"]} | null
}
```

- `GUIDED_EXISTING`: show `workflow.label` as the primary button and open that existing screen for the action's
  location.

  | Workflow key | Opens |
  |---|---|
  | `REVIEW_REPLIES` | reviews |
  | `POSTS` | posts |
  | `POST_SERIES` | post series |
  | `REVIEW_AUTOMATION`, `BUSINESS_CONTEXT`, `OWNER_SERVICES` | the location's page |
  | `GOOGLE_RECONNECT` | starts the existing reconnect flow |
  | `LOCATION_PHOTOS` | photo upload — mobile app only today |

- `MANUAL_OUTSIDE`: show the steps (fixed Sendlo text) and a link to Google Business Profile.
  - Link **only** to `https://business.google.com/`. Hard-code it rather than trusting `manual.url`.
  - A `workflow` here is a *related* Sendlo screen (e.g. `OWNER_SERVICES` for SVC_008), shown as a secondary
    button.
- `workflow.available: false` means the feature is switched off on this deployment. `mode` is then
  `MANUAL_OUTSIDE` and `manual` is present.
- `NONE`: show nothing. It does not occur on raised actions in practice.
- **Unknown `mode` or workflow key** (a newer backend): show the manual steps if any, otherwise nothing.
- **Older backends send no `fix`:** keep the previous "Sendlo can help" behaviour.

**Changed values (no shape change):**

- An action's `sendlo_action` is the catalogue's *current* mapping for its check, so it can differ from the stored
  snapshot:
  - `REVIEW_COLLECTOR` is never sent (owner decision D3);
  - photo upload (`GOOGLE_MEDIA_WRITE`) is now `SENDLO_AVAILABLE`;
  - logo/cover checks (PHO_003/004/012) have `null`.
- Audit findings (`GET /gmb/audits/{id}/findings`), `analysis.sendlo_actions` and the PDF never contain
  `REVIEW_COLLECTOR`.
- The shared display copy (`gmb-audit-copy.json`, version `2026-11-23.autofix-p1`) changed:
  - REV_001/REV_002 next steps say "each customer";
  - `GOOGLE_MEDIA_WRITE` is no longer "Planned".

  Both repos pin the new SHA-256.

### 27.27 GMB-AUTOFIX-P2 — business-description fixes (additive; disabled by default)

Backend rules: [`GMB_AUDIT_ARCHITECTURE.md`](GMB_AUDIT_ARCHITECTURE.md) §14.

- **The feature is off** unless `GMB_FIX_ENABLED` is on. Off means:
  - action items never report `AI_PROPOSAL`;
  - every write below returns 409 `FIX_DISABLED`;
  - reads, reject and cancel still work.
- **Nothing is published until the owner approves the exact text.** After approval only Sendlo's worker writes
  to Google.

**Action item (`fix`, from §27.26).** For PRF_002–005 / REL_001–003 while enabled:

```json
{"mode": "AI_PROPOSAL", "workflow": null, "manual": {...}, "proposal": {"kind": "DESCRIPTION", "sources": ["AI", "OWNER"]}}
```

**Endpoints** (Bearer JWT; a foreign id is 404):

| Method | Path | Body | Success | Errors |
|---|---|---|---|---|
| POST | `/gmb/actions/{action_id}/fixes` (+ optional `Idempotency-Key`) | `{source: "AI"\|"OWNER", text?}` | 201 `{fix, quota, created}` (replay → 200) | 403 `PLAN_REQUIRED` (AI); 409 `FIX_DISABLED`, `FIX_NOT_AVAILABLE`, `FIX_ALREADY_ACTIVE`, `ACCOUNT_DISCONNECTED`, `LOCATION_CONTENT_EXPIRED`, `PROFILE_NOT_VERIFIED`, `AI_UNAVAILABLE`, `GOOGLE_AUTH_FAILED`, `LOCATION_IDENTITY_INVALID` (the location's Google identity couldn't be confirmed — re-open the locations list), `RESOURCE_CHANGED` (an idempotent replay or regeneration whose fix was made for a different Google profile than the location now points to — make a new proposal); 422 description rules; 429 `PROPOSAL_LIMIT_REACHED` (`limit`, `resets_at`); 502 `FACTS_UNAVAILABLE` (Google's profile couldn't be read to check the text; nothing saved); 503 `ENTITLEMENT_UNAVAILABLE` |
| GET | `/gmb/fixes/{fix_id}` | — | fix | 404 |
| GET | `/gmb/locations/{location_id}/fixes?page=&page_size=` | — | fixes, newest first | 404 |
| GET | `/gmb/locations/{location_id}/fix-quota` | — | `{used, limit, remaining, resets_at}` | 404 |
| PUT | `/gmb/fixes/{fix_id}` | `{text, expected_version}` | fix (`owner_edited: true`) | 409 `VERSION_CONFLICT`, `INVALID_STATUS_TRANSITION`, `PROPOSAL_EXPIRED`; 422 rules; 502 `FACTS_UNAVAILABLE` |
| POST | `/gmb/fixes/{fix_id}/regenerate` | — | 201 `{fix, quota}` (counts) | as create |
| POST | `/gmb/fixes/{fix_id}/approve` | `{expected_version, approved_value_hash, consent: true}` | fix (`APPROVED`) | 422 `CONSENT_REQUIRED`, `APPROVAL_INCOMPLETE`, rules; 409 `VERSION_CONFLICT`, `VALUE_CHANGED`, `PROPOSAL_EXPIRED`; 403 `PLAN_REQUIRED`, `ACCOUNT_RESTRICTED`; 502 `FACTS_UNAVAILABLE`; 503 |
| POST | `/gmb/fixes/{fix_id}/reject` \| `/cancel` \| `/retry` | `{expected_version?}` | fix | 409 `INVALID_STATUS_TRANSITION`, `FIX_ALREADY_EXECUTING`, `NOT_RETRYABLE`, `PROPOSAL_EXPIRED` |

**Fix object fields:**
- identity: `id`, `action_id`, `location_id`, `check_id`, `fix_kind`, `status`, `version`, `is_terminal`;
- provenance: `proposal_source`, `owner_edited`;
- content:
  - `content_available` and `values {current, proposed, approved}`, which are null once the 30-day content
    window passed;
  - `proposed_value_hash` (echo it as `approved_value_hash`);
  - `max_length`, `validation[]`, `ai`;
- consent and execution: `approval`, `execution {attempt_count, next_attempt_at, write_started, failure_code,
  failure_retryable, google_result_code, applied_at, readback_checked_at, pending_recheck_until}`;
- UI flags: `allowed {edit, approve, reject, cancel, retry, regenerate}`, `in_progress`;
- dates: `proposal_expires_at`, `proposal_expired`, `content_expires_at`, `created_at`, `updated_at`,
  `completed_at`.

**Client rules:**
- Show current vs proposed, and label the proposal "not published".
- Require an explicit consent checkbox before approving. Bind it to the exact proposal (id + `version` +
  `proposed_value_hash`): a regenerated, replaced or edited proposal must start unticked.
- Poll while `in_progress`.
- Say "Live on Google" only for `APPLIED`. `ACCEPTED_PENDING_GOOGLE` means "waiting for Google's review".
- `STALE` means the description changed on Google and Sendlo did not overwrite it. With `failure_code =
  "base_superseded"` the change may also come from another Sendlo account connected to the same Google profile;
  that account's fix is never shown.
- `FAILED` with `execution.failure_code` `resource_changed` (the location now points to a different Google profile)
  or `location_identity_invalid`: nothing was sent to Google. Re-open the locations list, then make a new proposal.
- An `APPROVED` fix can keep waiting while another write to the same Google profile, possibly made through another
  Sendlo account, is still unresolved. Nothing is sent meanwhile.
- `REVERTED_BY_GOOGLE` is never re-sent.
- `GOOGLE_AUTH_FAILED` (a 409 on any request, or `execution.failure_code = "google_auth_failed"`) is a
  reconnect-required state: offer Reconnect Google and refetch accounts.
