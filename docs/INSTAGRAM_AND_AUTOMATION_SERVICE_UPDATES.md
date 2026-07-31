# Instagram-Service & Automation-Service — Endpoint Update Notice

> **Give this document to the frontend team as-is.** It covers everything that changed in
> `instagram-service` and `automation-service` since the last integration pass, generated directly
> from the current backend source (not from a changelog or ticket — verified against the actual
> routers/schemas/models). If you already started building against the previous contracts documented
> in `backend/docs/frontend-handbook/`, read §1 first — it's a breaking change for one field. If
> you're starting fresh, read this alongside `frontend-handbook/05-api-integration-guide.md`, which has
> also been updated to match.

---

## 0. Summary of what changed

| Area | What changed |
|---|---|
| **Instagram OAuth** | Migrated from **Facebook Login for Business** to **Instagram Login (Business Login for Instagram)**. The user authorizes directly with their Instagram account — there is no Facebook Page selection step anymore. |
| **`InstagramAccountResponse`** | `facebook_page_id` is **removed**. New profile fields added: `name`, `profile_picture_url`, `followers_count`, `media_count`, `biography`, `website`, `profile_refreshed_at`. |
| **New endpoint** | `POST /accounts/{account_id}/refresh-profile` — on-demand profile data refresh. |
| **New feature: Media** | Three new endpoints under `/accounts/{id}/media*` and `/media/{id}` — sync and browse a creator's own Instagram posts/reels locally. |
| **New feature: Message Templates** | Five new CRUD endpoints under `/message-templates` (automation-service) — a reusable, named template library, independent of automations for now. |
| **Automation CRUD** | **Unchanged.** All 5 `/automation/*` endpoints are exactly as previously documented. |
| **New backend workers** | `token_refresh_worker` and `profile_refresh_worker` (instagram-service) — no frontend action needed, but explains why profile data updates even without the user doing anything. |

Nothing in `auth-service`, `webhook-service`, or `payment-service` changed. The Nginx gateway routing
already covers every new path (see §5).

---

## 1. Breaking change: `facebook_page_id` is gone

If any frontend code reads `InstagramAccountResponse.facebook_page_id` — **remove it**. It no longer
exists in the response at all (the underlying column was dropped; there is no Facebook Page in the
Instagram Login flow). Nothing else about the connect/disconnect/list flow changed shape-wise beyond
the new profile fields being additive.

## 2. Instagram OAuth — user-facing behavior change

The consent screen the user sees during `POST /oauth/connect`'s redirect is now Instagram's own login
page (`instagram.com/oauth/authorize`), not Facebook's. There is **no Facebook Page picker** — whichever
Instagram account the user logs into and authorizes is the account that gets connected. If your UI copy
or onboarding screenshots reference "select your Facebook Page," update them — that step doesn't exist
anymore.

**New failure mode to handle**: `GET /oauth/callback` can now return (still **always HTTP 200**, per
the existing always-200 contract):
```json
{ "success": true, "message": "This Instagram account is a personal account. Connect a Business or Creator account to use Sendlo.", "data": null }
```
This replaces the old "none of your Facebook Pages have a linked Instagram Business account" message —
same "no `data`, inspect `message`" shape, different copy, and now surfaced as a **direct** account-type
check (the user's own account, not a Page's) rather than an indirect Page-linkage failure. Update your
callback-branch UI copy accordingly; the branching logic itself (inspect `data`/`message`, always 200)
is unchanged.

## 3. Updated `GET /accounts` / `GET /oauth/callback` response shape

```ts
interface InstagramAccount {
  id: string;
  instagram_user_id: string;
  username: string | null;
  account_type: "BUSINESS" | "MEDIA_CREATOR" | "PERSONAL" | null;
  name: string | null;                       // NEW — display name
  profile_picture_url: string | null;         // NEW
  followers_count: number | null;             // NEW
  media_count: number | null;                 // NEW
  biography: string | null;                   // NEW
  website: string | null;                     // NEW
  profile_refreshed_at: string | null;        // NEW — ISO 8601, when profile fields were last fetched
  connected: boolean;
  token_expires_at: string | null;
  created_at: string;
}
// REMOVED: facebook_page_id (no longer in the response — see §1)
```

All new fields are `null`-safe/best-effort — Meta doesn't guarantee every field on every response, and
an account with e.g. `biography: null` is still a perfectly connected account. Don't treat any of them
as required for the UI to function; design for their absence.

`GET /instagram/status` (the polling endpoint) is **unchanged** — same
`{connected, username, account_type, token_valid, webhook_subscribed}` shape as before.

## 4. New endpoint: `POST /accounts/{account_id}/disconnect` — unchanged. New: `POST /accounts/{account_id}/refresh-profile`

| | |
|---|---|
| **Purpose** | Re-fetch and store the latest profile fields (picture, followers, bio, etc.) for a connected account, on demand |
| **Auth** | Required |
| **Params (path)** | `account_id: string (UUID)` |
| **Body** | none |

**Success (200)**: updated `InstagramAccount` (§3 shape), `message: "Profile refreshed"`.
**Errors**: `404` if the account doesn't exist or isn't owned by the caller.

This does **not** touch the access token itself (that's the backend's own `token_refresh_worker`, fully
automatic, no frontend involvement). It only re-runs the profile-details fetch. Also happens
automatically on a schedule (every 24h by default) — this endpoint is for an explicit "Refresh" button,
not something you need to poll.

**Suggested UI**: a "Refresh" icon button next to the connected-account card, calling this on tap,
optimistically showing a spinner, then updating the displayed profile fields from the response.

## 5. New feature: Media (instagram-service)

Three new endpoints, all under `/api/v1` on instagram-service (Nginx already routes
`/api/v1/accounts*` and the new `/api/v1/media` prefix to it — no gateway changes needed on your end).

### `POST /accounts/{account_id}/media/sync`
| | |
|---|---|
| **Purpose** | Fetch new posts/reels from Meta and store them locally (incremental — cheap to call repeatedly) |
| **Auth** | Required |
| **Params (path)** | `account_id: string (UUID)` |
| **Body** | none |

**Success (200)**:
```ts
interface MediaSyncResult { synced_count: number; items: CreatorMedia[]; }
```
`synced_count` is how many **new** items were found this call — 0 is a normal, expected result once
everything is already synced, not an error. **Errors**: `404` if account not found/not owned.

### `GET /accounts/{account_id}/media`
| | |
|---|---|
| **Purpose** | List locally-synced media for an account — reads Sendlo's own storage, never calls Meta live |
| **Auth** | Required |
| **Params (query)** | `limit` (default 25, 1–100), `offset` (default 0) |

**Success (200)**:
```ts
interface MediaListResult { items: CreatorMedia[]; total: number; }
```
**This is the one paginated list endpoint in the entire product** — every other list endpoint
documented in the handbook is unpaginated. Use real offset-based pagination/infinite-scroll here,
unlike everywhere else.

### `GET /media/{media_id}`
Single media item detail. `404` if not found or not owned (ownership checked via `creator_id`, the
same identity as every other user-scoped resource).

### `CreatorMedia` shape
```ts
interface CreatorMedia {
  id: string;
  instagram_account_id: string;
  platform: string;                 // "INSTAGRAM" today — modeled as an enum for future platforms
  platform_media_id: string;
  caption: string | null;
  media_type: string | null;        // "IMAGE" | "VIDEO" | "CAROUSEL_ALBUM"
  media_product_type: string | null; // "FEED" | "REELS" | "STORY" — Reels are NOT a distinct media_type, check this field
  media_url: string | null;
  thumbnail_url: string | null;
  permalink: string | null;         // link to the post on instagram.com
  posted_at: string | null;
  like_count: number | null;
  comments_count: number | null;
  created_at: string;               // when Sendlo synced it, not when it was posted
}
```

**Frontend note**: to identify a Reel, check `media_product_type === "REELS"` — do **not** check
`media_type`, which is only ever `IMAGE`/`VIDEO`/`CAROUSEL_ALBUM` and never distinguishes a Reel from a
regular video post.

**Suggested screen**: a "Media Library" grid (thumbnail + caption preview + like/comment counts), with
a "Sync latest posts" button calling `POST .../media/sync`, and standard offset pagination for
`GET .../media`. First sync for a brand-new account pulls up to the latest 50 items; every sync after
that only fetches what's new.

## 6. New feature: Message Templates (automation-service)

Five new CRUD endpoints under `/api/v1/message-templates`, **not capability-gated** (unlike
`/automation/*`) — a creator can draft templates before finishing Instagram connection, since a template
is just reusable text with no Instagram account dependency yet.

> **Not yet wired to automations.** There is no `template_id` field on `Automation` — creating a
> template does not currently let you reference it from an automation's `message_template` field. This
> is a standalone CRUD resource today (a "template library" a creator can build up), not yet integrated
> into the automation-creation flow. Build the template library as its own section; don't build a
> "pick a saved template" selector into the automation-create form yet, since the backend has no field
> to store that reference in.

### `POST /message-templates`
| | |
|---|---|
| **Auth** | Required (no capability gate) |
| **Body** | `{ name: string(1-255), type?: "DM" \| "PUBLIC_REPLY" \| "GENERIC", content: string(1-4000) }` — `type` defaults to `"GENERIC"` |

**Success (201)**: `MessageTemplate` (below). **Errors**: `422` — empty/oversized name or content, **or**
an unknown `{{variable}}` token in `content` (see below) with `errors[]` entries like
`{"field": "content", "message": "unknown_variable:foo"}` per bad token.

### `GET /message-templates`
List the caller's templates (unpaginated, newest first).

### `GET /message-templates/{id}`
Detail. `404` if not found/not owned.

### `PATCH /message-templates/{id}`
All fields optional (`name`, `type`, `content`) — only send what changed (`{"extra": "forbid"}`, an
unknown field is a `422`). **Errors**: `404`; `422` (same name/content/variable rules as create); `409`
— optimistic-concurrency conflict (same `version`-column mechanism as `Automation` — refetch and
reapply on `409`, exactly like the automation-update flow already documented).

### `DELETE /message-templates/{id}`
Soft delete. `404` if not found/not owned.

### `MessageTemplate` shape
```ts
type MessageTemplateType = "DM" | "PUBLIC_REPLY" | "GENERIC";

interface MessageTemplate {
  id: string;
  user_id: string;
  name: string;
  type: MessageTemplateType;
  content: string;
  variables: string[];   // server-computed from `content` — read-only, never send this field yourself
  version: number;
  created_at: string;
  updated_at: string;
}
```

**`variables` is derived, not client-supplied.** The backend extracts every `{{token}}` in `content` at
create/update time and stores the de-duplicated, first-occurrence-ordered list — display it as "this
template uses: username, link" helper text, but never send it in a create/update request body (it isn't
in the request schema at all; only `name`/`type`/`content` are accepted).

**Allowed variables**: `{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`, `{{creator_name}}` — the
same five tokens the automation message-template renderer supports (`{{creator_name}}` is new since the
last pass; mirror all five in your placeholder-helper UI, not just the four previously documented for
`Automation.message_template`). Any other `{{token}}` in `content` is rejected at create/update time with
a `422` naming the specific bad token — mirror this allowlist client-side for instant feedback before
submit.

## 7. What did NOT change

- All 5 `/automation/*` endpoints (create/list/detail/update/delete) — identical request/response
  shapes, identical capability gate, identical error codes. See the existing
  `frontend-handbook/05-api-integration-guide.md` automation-service section — still fully accurate.
- `GET /instagram/status` — identical shape, identical polling recommendation.
- The capability gate itself (§4.11 of the auth chapter) — unaffected by any of this.
- `payment-service`, `auth-service`, `webhook-service` — untouched.

## 8. Recommended React Query hooks for the new endpoints

```ts
// instagram — profile refresh
function useRefreshProfile(accountId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => instagram.refreshProfile(accountId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: qk.instagramAccounts });
      qc.invalidateQueries({ queryKey: qk.instagramStatus });
    },
  });
}

// instagram — media
const qkMedia = {
  list: (accountId: string, page: number) => ["instagram", "media", accountId, page] as const,
  detail: (mediaId: string) => ["instagram", "media", "detail", mediaId] as const,
};

function useMediaList(accountId: string, { limit = 25, offset = 0 } = {}) {
  return useQuery({
    queryKey: qkMedia.list(accountId, offset),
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

// automation-service — message templates
const qkTemplates = {
  list: ["automation", "templates", "list"] as const,
  detail: (id: string) => ["automation", "templates", "detail", id] as const,
};

function useMessageTemplates() {
  return useQuery({ queryKey: qkTemplates.list, queryFn: automation.listTemplates, staleTime: 30_000 });
}
function useCreateMessageTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: automation.createTemplate,
    onSuccess: () => qc.invalidateQueries({ queryKey: qkTemplates.list }),
  });
}
function useUpdateMessageTemplate(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: MessageTemplateUpdateInput) => automation.updateTemplate(id, input),
    onSuccess: (updated) => {
      qc.setQueryData(qkTemplates.detail(id), updated);
      qc.invalidateQueries({ queryKey: qkTemplates.list });
    },
  });
}
function useDeleteMessageTemplate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => automation.deleteTemplate(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: qkTemplates.list }),
  });
}
```

## 9. Checklist for the frontend team

- [ ] Remove any reference to `facebook_page_id` from types/UI (§1)
- [ ] Update onboarding copy/screenshots that mention "select a Facebook Page" (§2)
- [ ] Update `InstagramAccount` type with the 7 new profile fields, drop `facebook_page_id` (§3)
- [ ] Handle the new "personal account" `GET /oauth/callback` message branch (§2)
- [ ] Build the "Refresh profile" action (§4)
- [ ] Build the Media Library screen — the one place real pagination is needed (§5)
- [ ] Build the Message Template library screen — standalone, not wired into automation-create yet (§6)
- [ ] Confirm automation CRUD integration is untouched — no action needed there (§7)
