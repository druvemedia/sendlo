# 13. Review Collector (businesses, campaigns, QR, questionnaires, inbox)

> **New chapter (2026-10-03).** Verified against `review-service` at `main` @ `9ce9b53`: routes from the
> service's generated OpenAPI schema, fields from `review-service/app/schemas/*.py`, limits from
> `review-service/app/core/config.py` (code defaults; production values could differ via env).
> All paths are under `/api/v1`. Audience: web and mobile client engineers.
>
> This chapter is the client contract. The longer product/UX specification lives in
> [`FRONTEND_REVIEW_COLLECTOR_AUDIT.md`](../FRONTEND_REVIEW_COLLECTOR_AUDIT.md) and
> [`FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md`](../FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md),
> which were re-baselined on the same date. Where they disagree with this chapter, this chapter wins.

## Scope: which surface is for which client

| Surface | Paths | Auth | Intended clients |
|---|---|---|---|
| **Owner console** | `/review/*` (42 routes) | Creator Bearer JWT | **Web dashboard.** The backend places no restriction on mobile, and every route works from a mobile client. Whether the mobile app ships Review Collector screens is a **product decision that has not been made**: the RC frontend audit lists the mobile app as having "no Review Collector surface planned." Treat this chapter as the contract if/when it does. |
| **Customer collector** | `/r/{public_token}/*` (18 routes) | None (bearer-of-token `public_token` + `session_token`) | **Web only.** Anonymous customers reach it by scanning a campaign QR that opens the customer web app on `https://sendlo.one/r/{public_token}`. The creator mobile app must **not** call these routes. |
| Super Admin | `/admin/review/*` | Admin JWT + RBAC | Admin console only (see `docs/admin-frontend-integration/`) |
| Internal | `/internal/review/*` | Service credential | Never a client |

The hierarchy is **Business → Location → Campaign**. A campaign owns one public QR/link. There is no
server-side "current business"; keep the selection in client state and pass ids explicitly.

## Owner console endpoint summary

| Area | Method + path |
|---|---|
| Businesses | `POST/GET /review/businesses`, `GET/PATCH/DELETE /review/businesses/{business_id}` |
| Business images | `POST/DELETE /review/businesses/{business_id}/logo`, `POST/DELETE /review/businesses/{business_id}/welcome-image` |
| Locations | `POST/GET /review/businesses/{business_id}/locations`, `GET/PATCH/DELETE /review/locations/{location_id}` |
| Campaigns | `POST/GET /review/locations/{location_id}/campaigns`, `GET/PATCH/DELETE /review/campaigns/{campaign_id}`, `POST …/activate`, `POST …/deactivate` |
| QR | `GET /review/campaigns/{campaign_id}/qr?format=png\|svg` |
| Catalog (niches/services) | `GET /review/catalog?include_inactive=false` |
| Business context | `GET/POST /review/businesses/{business_id}/context`, `POST …/context/{version_id}/activate` |
| Offered services | `GET/PUT /review/businesses/{business_id}/services` |
| Questionnaires | `POST/GET …/services/{service_id}/questionnaire-drafts`, `GET …/questionnaire-drafts/{version_id}`, `POST …/{version_id}/publish`, `POST …/{version_id}/discard`, `GET …/services/{service_id}/questionnaire` (published) — all under `/review/businesses/{business_id}` |
| Analytics | `GET /review/analytics/{overview,funnel,campaigns,timeseries,ratings,services}` |
| Inbox | `GET /review/reviews`, `GET /review/feedback` |

All owner routes: ownership is checked server-side, and a resource that doesn't exist or isn't yours is
`404`. Unknown body fields are rejected (`extra: "forbid"` → `422`).

Every owner route except the `GET`s and `POST …/deactivate` answers **403** `ACCOUNT_RESTRICTED` while the
account is being deleted, and **503** `TEMPORARILY_UNAVAILABLE` while that can't be confirmed (H1, 2026-11-24;
[Chapter 15 §15.7](15-account-deletion.md#157-restricted-accounts-on-other-services-routes-h1-2026-11-24)).

---

## Businesses

### `POST /review/businesses` · `PATCH /review/businesses/{business_id}`

```json
{ "name": "Acme Salon", "description": "Unisex salon in Indiranagar", "niche": "salon", "niche_id": "a1b2…" }
```
| Field | Create | Update |
|---|---|---|
| `name` | required, 1–255 | optional, 1–255 |
| `description` | optional, ≤ 8000 | optional, ≤ 8000 |
| `niche` | optional free text, ≤ 120 | optional |
| `niche_id` | optional UUID from `GET /review/catalog` | optional |
| `is_active` | — | optional bool |

`PATCH` applies only the fields you send.

**`BusinessResponse`** (create, get, list items, update, and every image call):
```json
{
  "id": "b7…", "name": "Acme Salon", "description": "…", "niche": "salon", "niche_id": "a1b2…",
  "is_active": true,
  "logo_url": "<BUSINESS_IMAGE_PUBLIC_BASE_URL>/b7…/logo/5e…webp",
  "welcome_image_url": null,
  "created_at": "…", "updated_at": "…"
}
```
`GET /review/businesses` returns an unpaginated array. `DELETE` permanently deletes the business
(message "Business deleted").

### Business images (logo and welcome image)

| | Logo | Welcome image |
|---|---|---|
| Upload | `POST /review/businesses/{id}/logo` | `POST /review/businesses/{id}/welcome-image` |
| Remove | `DELETE /review/businesses/{id}/logo` | `DELETE /review/businesses/{id}/welcome-image` |
| Body | `multipart/form-data`, one field named **`file`** | same |
| Max size | 8 MB (`BUSINESS_IMAGE_MAX_BYTES`) | 8 MB |
| Accepted formats | JPEG, PNG, WEBP (by decoded content, not file name) | same |
| Server processing | Shrunk to fit **1024 px** (never upscaled), re-encoded **WEBP** q85 | Shrunk to fit **1920 px**, WEBP q85 |
| Rate limit | 20 uploads / hour per user, shared by both (`BUSINESS_IMAGE_RATE_LIMIT_PER_HOUR`) | same |
| Response | `200` + full `BusinessResponse` with the new URL | same |

Errors (`422 VALIDATION_ERROR`): "Image exceeds the size limit", "File is not a valid image",
"Unsupported image format: …", "Image dimensions are too large". `429` when rate-limited.

Every upload gets a **new URL** (new object key); the old object is deleted afterwards. Image URLs are
public GETs served through Nginx at `/business-images/…` (cacheable, immutable). The host prefix comes
from the backend's `BUSINESS_IMAGE_PUBLIC_BASE_URL`, so always use the URL exactly as returned, so `<Image>`/`<img>`
can load them directly without auth. The same `logo_url`/`welcome_image_url` also appear in the public
collector's landing payload.

Mobile upload example (React Native):
```ts
const form = new FormData();
form.append("file", { uri: asset.uri, name: "logo.jpg", type: asset.mimeType ?? "image/jpeg" } as any);
await api.post(`/review/businesses/${businessId}/logo`, form); // let the client set the multipart boundary
```

---

## Locations

`POST /review/businesses/{business_id}/locations` · `PATCH /review/locations/{location_id}`
```json
{ "name": "Indiranagar", "address": "12th Main…", "area_served": "East Bengaluru",
  "google_review_url": "https://g.page/r/…/review" }
```
`name` required on create (1–255); `address` ≤ 1024; `area_served` ≤ 255; `google_review_url` ≤ 2048;
`is_active` on update only.

`LocationResponse`: `id, business_id, name, address, area_served, google_review_url, is_active,
gmb_location_id, created_at, updated_at`. The list is unpaginated.

`gmb_location_id` is the Google location the owner linked, or null. It is set only with
`PUT /review/locations/{location_id}/google-location` ([chapter 16](16-business-analytics.md#qr-campaigns)).

---

## Campaigns

`POST /review/locations/{location_id}/campaigns` · `PATCH /review/campaigns/{campaign_id}`
```json
{ "name": "Front desk", "campaign_type": "RECEPTION", "google_review_url": null, "settings": {} }
```
- `campaign_type`: `RECEPTION` | `BILLING` | `STAFF` | `WHATSAPP` | `OTHER` (default `OTHER`). This is a
  reporting label only and doesn't change behaviour.
- `google_review_url`: optional per-campaign override (≤ 2048).
- `settings`: an **opaque** JSON object the backend never reads. Its serialized size is capped at
  8000 bytes (`REVIEW_CAMPAIGN_SETTINGS_MAX_BYTES`).
- `is_active` on update; or use `POST /review/campaigns/{id}/activate` and `/deactivate`.

`CampaignResponse`:
```json
{
  "id": "c3…", "location_id": "l2…", "name": "Front desk", "campaign_type": "RECEPTION",
  "public_token": "Xk9…", "public_review_url": "https://sendlo.one/r/Xk9…",
  "google_review_url": null, "effective_google_review_url": "https://g.page/r/…/review",
  "is_active": true, "settings": {}, "created_at": "…", "updated_at": "…"
}
```
`effective_google_review_url` is the campaign override, falling back to the location's URL.
The QR encodes `public_review_url` (`REVIEW_PUBLIC_BASE_URL`, default `https://sendlo.one`, + `/r/{public_token}`) with
`?s=qr` added, so scans can be told apart from opened links. Codes made before Task 16 lack it and keep working. A deactivated campaign's link returns `410` to customers.

### QR code — `GET /review/campaigns/{campaign_id}/qr?format=png|svg`

- `format` defaults to `png`. Anything other than `png`/`svg` is `422`.
- The response is a **raw image body** (`image/png` or `image/svg+xml`), **not** the JSON envelope. Errors
  (401/404/422) still come back as the normal JSON envelope, so check `Content-Type` before treating
  the body as an image.
- It requires the Bearer token, so you can't point an `<img src>`/RN `<Image source={{uri}}>` at it.
  Fetch it with auth and display or save the result:

```ts
// Web
const res = await fetch(`${API}/api/v1/review/campaigns/${id}/qr?format=png`, { headers: { Authorization: `Bearer ${token}` } });
if (!res.ok || !res.headers.get("content-type")?.startsWith("image/")) throw await res.json();
const url = URL.createObjectURL(await res.blob());

// React Native (Expo): download straight to a file, then show/share it
import * as FileSystem from "expo-file-system";
const { uri, status, headers } = await FileSystem.downloadAsync(
  `${API}/api/v1/review/campaigns/${id}/qr?format=png`,
  FileSystem.cacheDirectory + `qr-${id}.png`,
  { headers: { Authorization: `Bearer ${token}` } },
);
// status === 200 and headers["Content-Type"] is image/png → <Image source={{ uri }} />
```
The QR is rendered fresh on every call and nothing is stored. Cache it client-side per campaign id;
it only changes if the public token or base URL changes. Alternatively, render your own QR from
`public_review_url` + `?s=qr`.

---

## Catalog — `GET /review/catalog`

Read-only list of niches and their services, used to pick `niche_id` for a business. Bearer required.
Query `include_inactive` (default `false`).
```json
{ "niches": [ { "id": "…", "slug": "salon", "name": "Salon", "is_active": true,
  "services": [ { "id": "…", "slug": "haircut", "name": "Haircut", "description": null, "position": 1, "is_active": true } ] } ] }
```

## Offered services — `GET/PUT /review/businesses/{business_id}/services`

`GET` → `{ "niche_id": "…"|null, "services": [ { "id", "slug", "name", "description", "position", "is_enabled" } ] }`
(the business's niche services, with `is_enabled` showing which ones are live for customers).

`PUT` body: `{ "enabled_service_ids": ["…", "…"] }` (≤ 100 ids; replaces the set). Returns the same shape
as `GET`. With no niche set, there is nothing to enable — set `niche_id` on the business first.

## Business context — AI grounding

- `GET /review/businesses/{business_id}/context` →
  `{ versions: [...], active_owner: Version|null, active_super_admin: Version|null }`.
- `POST /review/businesses/{business_id}/context` saves a **new owner version** (all fields optional):
  `brand_tone` (≤255), `language` (≤16), `preferred_terminology` (object), `services`, `products`,
  `areas_served`, `emphasize`, `avoid`, `seo_keywords` (string arrays), `review_writing_preferences`
  (≤8000), `additional_instructions` (≤8000).
- `POST …/context/{version_id}/activate` makes an older version active again.

Version fields: `id, business_id, source, version, is_active`, the content fields above,
`created_by_user_id, created_by_admin_id, created_at, updated_at`. The `SUPER_ADMIN` layer is written
only by admins; owners can read it.

## Questionnaires (per offered service)

Base: `/review/businesses/{business_id}/services/{service_id}`

| Call | Body / result |
|---|---|
| `POST …/questionnaire-drafts` | `{ "objective": "…" }` (optional, ≤2000). **Synchronous AI generation** — allow several seconds and show progress. Returns a draft version. |
| `GET …/questionnaire-drafts` | `{ drafts: [DraftVersionSummary] }` |
| `GET …/questionnaire-drafts/{version_id}` | `DraftVersionResponse` incl. `questions[]` (`id, kind, prompt, position, is_required, max_length, options[]`) |
| `POST …/questionnaire-drafts/{version_id}/publish` | `{ question_set_version_id, version, status, published_at, previous_version_id }` — replaces what customers see |
| `POST …/questionnaire-drafts/{version_id}/discard` | `{ question_set_version_id, status }` |
| `GET …/questionnaire` | The **currently published** questionnaire (`id, version, status, is_business_override, published_at, question_count, questions[]`); `404` if nothing is published yet |

## Analytics — `GET /review/analytics/*`

Common query: **required** `business_id`; optional `campaign_id`, `location_id`; `period` (default
`last_7_days`; one of `today`, `yesterday`, `last_7_days`, `last_30_days`, `this_week`, `last_week`,
`this_month`, `last_month`, `custom`). `custom` requires `date_from` and `date_to` (`YYYY-MM-DD`). The
range may be at most 366 days (`REVIEW_ANALYTICS_MAX_RANGE_DAYS`), else `422`.

| Endpoint | Extra params | Response (top-level fields) |
|---|---|---|
| `/overview` | — | `date_from, date_to, campaigns_in_scope, totals{}, conversions{numerator,denominator,pct}, deltas_vs_previous_period{}` |
| `/funnel` | — | `date_from, date_to, stages[{key,label,count,step_conversion_pct}], overall_conversion_pct` |
| `/campaigns` | (no `campaign_id`) | `campaigns[{campaign_id, campaign_name, campaign_type, is_active, sessions_started, questionnaire_completed, reviews_collected, reviews_generated, reviews_copied, google_redirects, redirect_conversion_pct}]` |
| `/timeseries` | **required** `metric` ∈ `sessions_started`, `sessions_rated`, `reviews_collected`, `private_feedback`, `reviews_generated`, `reviews_copied`, `google_redirects` | `metric, granularity, date_from, date_to, points[{date,value}]` |
| `/ratings` | — | `distribution{}, total, positive, negative, positive_pct, average` |
| `/services` | — | per-service selection stats |

Analytics are counts only; no customer text appears here. Read the text in the inbox.

`GET /review/analytics/summary` covers all of the owner's businesses, with comparisons and how the page was opened:
[chapter 16](16-business-analytics.md).

## Inbox — reviews and private feedback

Both are paginated (`page` default 1; `page_size` default 25, max 100; totals in `metadata`), ordered
newest submission first, and require `business_id`.

| | `GET /review/reviews` (Google branch, 4–5★) | `GET /review/feedback` (private branch, 1–3★) |
|---|---|---|
| Filters | `campaign_id`, `location_id`, `rating` (4–5), `date_from`, `date_to` | `campaign_id`, `location_id`, `rating` (1–3), `date_from`, `date_to` |
| Item | `id, session_id, campaign_id, location_id, rating, submission_status, generation_status, generated_text, edited_text, services_selected[{service_id, slug, name, question_set_version_id}], google_redirect{copied, copied_at, redirected, redirected_at}, created_at` | `id, session_id, campaign_id, location_id, rating, submission_status, feedback_text, created_at` |

No customer device/IP/referrer/session token is ever returned. Text past the retention window comes
back redacted by the retention worker. Show it as-is.

---

## Customer collector (`/r/*`) — web only

The customer web app (not the creator app) uses these. They're listed so mobile engineers know they
exist and **don't** call them. Full flow and state machine:
[`FRONTEND_REVIEW_COLLECTOR_AUDIT.md`](../FRONTEND_REVIEW_COLLECTOR_AUDIT.md) §3.1.

`GET /r/{t}` (landing: business name, niche, **`logo_url`, `welcome_image_url`**) · `POST /r/{t}/session` ·
**`GET /r/{t}/session?session_token=`** (current `state, rating, route, google_review_url` — read-only,
any stage; `404` unknown token/session, `410` inactive campaign or expired session) ·
`POST /r/{t}/rating` · `GET/POST /r/{t}/services` · `GET /r/{t}/questionnaire` · `POST /r/{t}/answers` ·
`POST /r/{t}/questionnaire/complete` · `POST /r/{t}/feedback` (`text` **required**, 1–4000 chars by default) ·
`POST /r/{t}/words` (`text` **optional**, defaults to `""`, ≤5000 by default) · `POST/GET /r/{t}/review` ·
`POST /r/{t}/review/regenerate` · `PUT /r/{t}/review/text` · `POST /r/{t}/review/copy` ·
`POST /r/{t}/review/redirect` · `GET /r/{t}/review/handoff`.

These routes are IP-rate-limited inside review-service and are also served on the `sendlo.one` host.
`POST /r/{t}/review` runs synchronous AI generation, which is why Nginx gives `/api/v1/r` a 90 s read
timeout.
