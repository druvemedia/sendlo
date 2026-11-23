# Sendlo AI Audit & Auto-Fix Engine — Phase 1 Readiness Audit

| | |
|---|---|
| Date | 2026-11-23 |
| Type | Audit only. No code, migrations, configuration or Google calls were changed or made. |
| Backend revision read | `fix/gmb-oauth-invalid-grant` @ `6d4cbfa` (= `main` @ `ef253f5` + the unmerged OAuth fix); clean tree |
| Web revision read | `druvemedia/sendlo-frontend` `main` @ `043d23a` |
| Mobile revision read | `druvemedia/sendlo-mobile` `main` @ `cee254d` |
| Production | Not accessed for the original audit. Read-only checks on 2026-11-23 after approval: see §0 |
| Status | **Approved 2026-11-23 for P1–P4** (owner decisions D1–D6, §0). P1 committed on `main` (not pushed); P2 not started. |

Evidence convention: `path:line` is code read during this audit. "Google:" marks a fact taken from Google's
current public documentation (URLs in Appendix A), read on 2026-11-23.

---

## 0. Reconciliation after owner approval (2026-11-23)

The owner approved decisions D1–D6. This section records what was re-verified afterwards and which statements
below were wrong. Where this section and the body disagree, this section is correct.

### 0.1 Owner decisions (approved)

| # | Decision |
|---|---|
| D1 | Freeze exception for **P1–P4 only**. P5–P8 need separate approval |
| D2 | Every individual Google profile write needs prior, specific, express owner approval of the exact value |
| D3 | Remove rating-based review gating; every customer gets equal access to the genuine Google review link; stop recommending gating in the Action Center; pause AI-generated customer review text pending compliance review |
| D4 | Google before-values ≤ 30 days; published approved text cleared in the same window; hashes kept; non-content fix event metadata 12 months (subject to legal/privacy review); no automatic rollback |
| D5 | P1 existing workflows + manual guidance; P2 description; P3 services; P4 owner-confirmed facts (hours, attributes, phone, website, service areas, booking links). Never: business name, primary category, address, open/closed status, verification, Google-made edits |
| D6 | Paid plans only at first, with a configurable monthly AI proposal limit, based on the real entitlement model. Accepted detail: trials count while `subscription_active=true`; the 3-day past-due grace is acceptable; 20 per location per UTC calendar month, configurable in gmb, with no payment-service change; read the shared Redis entitlement cache with no RabbitMQ consumer, failing closed (P1 report §7.4) |

### 0.2 OAuth prerequisites (B1, B2): verified status

| Item | Status | Evidence |
|---|---|---|
| OAuth consent screen publishing status | **Not verified. Still an owner action.** It can only be seen in the Google Cloud Console (project 531584733741), which this session cannot access. Nothing found contradicts the 2026-11-22 diagnosis (refresh tokens dying about 7 days after each reconnect, the Testing-mode signature) | — |
| `6d4cbfa` merged? | **No.** `git fetch` 2026-11-23: `origin/main` = `ef253f5`; `6d4cbfa` is contained only in `fix/gmb-oauth-invalid-grant` (local and origin) | `git branch -a --contains 6d4cbfa` |
| `6d4cbfa` deployed? | **No.** Production `/opt/services/sendlo` HEAD is `219bdf8` (committed 2026-11-03), and `sendlo-gmb-service` started 2026-11-03T17:07Z. Read-only `ssh myserver` check | `git log -1` on the host |

So B1 and B2 are both still open and still block P2: P2's worker writes and read-back checks run in the background
and would fail at the next refresh-token expiry.

### 0.3 Production flags (B3): now known

Read-only `docker exec sendlo-gmb-service printenv` (values only, no secrets):

- `GMB_LOCATION_PHOTOS_ENABLED=true`
- `GMB_AUDIT_AI_PROVIDER=remote`
- `GMB_AUDIT_PERFORMANCE_ENABLED=true`
- `GMB_AUDIT_SCHEDULES_ENABLED=true`

Nine gmb containers run, including `sendlo-gmb-location-photo-worker`. Consequences:

- Photo upload *is* a live capability in production, so the catalogue's "planned" label was wrong in practice, not
  only in code.
- Production audits use a remote AI provider. Narrative wording therefore matters for compliance (§0.5, remaining
  issue R2 in the P1 report).
- The search-term data the keyword engine (§9) needs is already collected in production.

### 0.4 Outdated or incorrect statements in this report

| Where | Said | Correct |
|---|---|---|
| §1, §3, §10.4 | 120 checks, catalogue `2026.10.1` | **135 checks**, catalogue `2026.10.2` at audit time (now `2026.11.1`). The figure came from the stale header of `GMB_AUDIT_ARCHITECTURE.md` §3; the table under that header already listed all 135 (corrected in P1) |
| Header | Production not accessed / flags unknown | Read-only checks done (§0.2, §0.3) |
| §19 B3 | Flags unknown | Resolved (§0.3) |
| §6, review rows | Review Collector named only as a gating risk | The catalogue's own fixed text also told owners to "Ask **satisfied** customers for reviews" (REV_001) and "keep collecting reviews from **happy** customers" (REV_002), and the display copy said the same. That is selective solicitation too. Corrected in P1 |
| §2.3 | 11 photo checks carry `GOOGLE_MEDIA_WRITE` | Correct. P1 keeps it for the 8 gallery checks (now AVAILABLE) and removes it from PHO_003/004/012 (logo/cover), because Sendlo cannot set those and P5 is not approved |

### 0.5 Not changed by P1 (still true)

- No Google profile write exists. P1 adds no Google call of any kind.
- Everything in §6 and §7 about P2–P4 still holds. The P2 plan is in `AI_GMB_AUTOFIX_P1_REPORT.md` §7.

## 1. Executive summary

**Most of the "audit" half of this feature already exists and is production-grade. The "auto-fix" half does not.**

What already exists (verified in code, not only in docs):

- A **deterministic audit engine** in gmb-service: 135 checks, catalogue `2026.10.2` at the time of this audit (now
  `2026.11.1`, §0), 9 domains, versioned rules,
  per-source failure isolation, scores, coverage and confidence, plus a risk gate (`app/services/audit/`).
- An **AI narrative layer** that cannot change facts or scores. It uses strict JSON output, mandatory citations,
  number grounding, ranking/competitor/penalty bans, review-excerpt privacy screening and a deterministic template
  fallback (`app/services/audit/ai.py`, 1,173 lines).
- **Audit history, PDF reports and recurring schedules.** Schedules are behind a flag that is off by default.
- An **Action Center** (`gmb_audit_actions`). It holds one live item per (user, location, check), with an owner
  status (OPEN → IN_PROGRESS → COMPLETED/DISMISSED) and a separate audit-driven verification
  (PENDING / STILL_DETECTED / VERIFIED_FIXED). Its code docstring states that it **never writes to Google**.
- **Three Google write paths, each with careful safety design:**
  - review replies: reconciled before writing; consented `AUTO_4_5` auto-replies;
  - Local Posts: create, patch and delete, with `PUBLISH_UNKNOWN` handling and owner-verified publication;
  - photo uploads (`media.create`): UNKNOWN outcomes are never blindly retried.
- **Web UI** for audits, findings, history, PDF, schedules and the Action Center.

What does **not** exist:

- **No profile-field write path at all.** No `locations.patch` (description, services, hours, phone, website,
  categories), no `locations.updateAttributes`, no Place Action Links write, and no PROFILE/COVER photo upload.
  The catalogue already marks these as `SENDLO_FUTURE` ("planned").
- No AI-generated *proposed values*, no approval/consent record, no execution queue, no before/after snapshot, and
  no write verification for profile edits.
- No website analysis, no search-volume or ranking data, and no competitor data (the Places client exists, is
  switched off, and has no caller).
- No audit or Action Center screens in the **mobile** app.
- No admin monitoring of GMB audits or actions. admin-service only calls gmb-service for user purge.

**Hard blockers before any auto-fix work ships:**

1. **Google OAuth refresh tokens die every 7 days.** Root cause established 2026-11-22: the consent screen is most
   likely in Testing status. Any background execution or verification fails at that point. The owner must publish
   the OAuth app, and code fix `6d4cbfa` is still unmerged and undeployed.
2. **Google API policy requires the user's "prior specific and express consent"** before automated listing edits,
   and forbids using the API "to automatically revert changes made by Google". Approval must be a recorded,
   per-change act. A policy breach can disable Sendlo's *whole* Google API project, for every customer.
3. **Review Collector review gating (pre-existing).** `review-service/app/services/collector_service.py:133` gives the
   Google review link only to customers who rate ≥ 4 (`GOOGLE_ROUTE_MIN_RATING = 4`). Google's policy prohibits
   "selectively solicit[ing] positive reviews". The Action Center recommends this feature today for REV_001, 003, 004
   and 005. An auto-fix engine must not amplify it. An owner/legal decision is needed (§19, D3).
4. **The 30-day Google Content retention rule** limits how long "original value" snapshots, and therefore any rollback,
   can be kept (§8.6).
5. **Process:** a backend feature freeze has been in effect since 2026-08-01 (owner decision). GMB work has continued
   under it, so this feature needs an explicit scope approval as a freeze exception.

**Recommendation.** Build the auto-fix engine inside **gmb-service**: no new microservice, no RabbitMQ, one new worker
process using the existing DB-claim pattern. Extend the existing Action Center rather than replacing it. Deliver in
small, separately verified phases:

- first, connect the Action Center to the write paths that already exist (no new Google writes);
- then **one** profile write (business description) end-to-end with approval, stale-value protection and read-back
  verification;
- then services, then owner-supplied facts (hours, attributes, links), and only later any automatic execution.

In v1, no profile field is changed without a per-change owner approval. Business name, primary category, address,
open/closed status and verification are never changed by Sendlo.

---

## 2. Existing architecture findings

### 2.1 Service map (relevant services only)

| Service | Relevance | What it has today (verified) |
|---|---|---|
| **gmb-service** (:8022, schema `gmb`) | **Primary home** | OAuth, discovery, review sync, AI review replies (manual + consented `AUTO_4_5`), Local Posts (generate, edit, approve, publish, schedule, recurring series, AI images), owner services, business context and logo, location photos, deep audits, PDF, Action Center, audit schedules, Places client (off). ~75 routes in `app/api/v1/*.py`; 8 worker modules in `app/workers/` |
| **ai-lib** (`sendlo_ai`) | Reused | Provider-neutral adapters (OpenAI, Gemini, xAI), `ProviderRouter` (sequential fallback, chain deadline, one-more-provider on invalid output), error taxonomy. **No prompts, no persistence, no cost tracking** (README "does NOT do") |
| **review-service** | Indirect | Source of truth for AI provider configuration (`review.ai_provider_configs`, admin-managed); gmb reads it through `remote_provider_config.py`. Also the Review Collector (rating routing, AI-drafted customer reviews — see blocker 3) |
| **notification-service** | Later phase | Push and in-app notifications driven by RabbitMQ events. **It consumes no `gmb.*` events today** (grep: no matches) |
| **admin-service** | Later phase | RBAC, admin audit log, deletion saga. Its GMB client has only `purge_user` (`admin-service/app/clients/gmb_service_client.py:18`) |
| **usage-service** | Possible | Usage ledger (`usage_ledger`, `(event_id, metric)` unique). Not used by GMB AI today |
| **analytics-service** | Not needed | Raw events and daily aggregates. No GMB-specific use is needed for v1 |
| **automation-service** | **Not relevant** | Instagram comment/workflow automation. Reusing it for GMB fixes would break AGENTS.md §8 (no channel coupling in the automation core) |
| **auth-service** | Reused | JWT. gmb uses `sendlo_shared.security.build_current_user_id_dependency` (`gmb-service/app/api/deps.py:330`) |
| **shared-lib** (`sendlo_shared`) | Reused | `EncryptedString` (token encryption), Redis locks and rate limit, event bus, `account_restrictions`, response envelope, logging |
| **sendlo-frontend** (web) | Extend | Full audit UI and Action Center (`src/components/gmb/action-center.tsx`, `audit-*.tsx`, `src/hooks/gmb/useGmbActions.ts`). **No photo upload UI** |
| **sendlo-mobile** | New screens | GMB connect, locations, reviews and replies, posts, series, schedule, **photos**. **No audits, findings or Action Center** |

### 2.2 gmb-service in detail

**OAuth** (`app/services/oauth_service.py`, `google_client.py:714-911`):

- Scopes `openid email https://www.googleapis.com/auth/business.manage` (`core/config.py:69`).
- `access_type=offline`, `prompt=consent`, `include_granted_scopes=true`.
- Tokens are stored encrypted (`EncryptedString`). The granted scope is stored and checked by audit check RSK_008.
- `business.manage` covers every read and write this feature needs. **No new scope is required.**

**Google client** (`app/services/google_client.py`, the only file that talks to Google):

| Kind | Methods |
|---|---|
| Reads | `list_business_accounts`, `list_locations`, `get_location` (narrow mask), `get_location_for_audit` (wide mask incl. `profile`, `serviceItems`, `specialHours`, `moreHours`, `serviceArea`, `metadata`), `get_categories`, `get_google_updated`, attributes (set and available), reviews, local posts, media, Performance metrics, **search keywords**, Verifications, Place Action links and types |
| Writes | `update_review_reply` (v4 PUT), `create_local_post` / `patch_local_post` / `delete_local_post`, `start_media_upload` + `upload_media_bytes` + `create_location_media` / `delete_location_media` |
| **Missing** | `locations.patch`, `locations.updateAttributes`, `placeActionLinks.create/patch` |

Error classification is already rich: `GoogleRateLimitedError` (with `retry_after`), `GoogleInvalidRequestError`
(with field paths), `GooglePermissionDeniedError`, `GoogleResourceNotFoundError`, `GoogleAuthExpiredError` and the
`GoogleOAuthError` hierarchy (grant retirement on the fix branch).

**Workers.** All workers poll Postgres with claim tokens; none uses RabbitMQ for work dispatch:

`gmb_audit_worker`, `location_photo_worker`, `post_schedule_worker`, `post_series_worker`, `reply_automation_worker`,
`review_sync_worker`, `profile_retention_worker`, `post_content_retention_worker`. RabbitMQ is used only to publish
`gmb.review.discovered` and `gmb.status.changed` from the review-sync worker.

**Audit-related tables:**

- `gmb_audits` (`app/models/gmb_audit.py`): lifecycle, claim, scores, findings JSONB, evidence JSONB (expires),
  `ai_status`/provider/model, retention timestamps, schedule slot, `followup_at`.
- `gmb_audit_actions` (`app/models/gmb_audit_action.py`): described above. Partial unique index
  `uq_gmb_audit_actions_live_check`, an optimistic `version`, `expires_at` tied to audit result retention.
- `gmb_audit_schedules`.

**Owner-authored facts** (not Google Content, so no 30-day expiry). These are the natural **"verified fact" source**
for AI proposals:

- `gmb_business_context`: business name, category, description, tone, language, brand instructions, forbidden
  topics, preferred phrases, time zone, logo.
- `gmb_owner_services`: name, description, active.

**Ownership pattern.** Every owner read or write joins `resource.user_id == caller` **and**
`GmbAccount.user_id == caller` through the location (`gmb_audit_action_repository.py:53-60`). A foreign or unknown
id returns 404, so existence never leaks.

**Account restriction.** gmb has an `account_restriction_snapshot` (migration `e4d1b6c3a5f8`), so a suspended user
can be blocked from writes.

### 2.3 Documentation drift found

| Doc claim | Code reality |
|---|---|
| `GOOGLE_MEDIA_WRITE` is "planned" (`registry.py:104`, `display_copy.json:1119`) on 11 photo checks | GMB-PHOTOS-1 photo upload to Google exists (`location_photo_service.py`, flag `GMB_LOCATION_PHOTOS_ENABLED`, default off). It deliberately excludes PROFILE/LOGO/COVER (`models/enums.py:747`), so PHO_003, PHO_004 and PHO_012 remain genuinely "planned" |
| `00-current-state.md`: gmb "73 HTTP routes, 7 workers" | 8 worker modules (`location_photo_worker` added) |
| Web Action Center comment: "Nothing here changes the Google profile" | Correct today. It will need to change with this feature |

---

## 3. Existing reusable components

| Need | Reuse | Classification |
|---|---|---|
| Detect problems | Audit engine, 135 checks, scores, risk gate | **Reusable** |
| Explain issues | Catalogue text + AI narrative with validator | **Reusable** |
| Track items across audits | `gmb_audit_actions` (matching on `check_id`, verification by re-audit) | **Reusable** |
| Re-audit after a fix | `POST /gmb/audits` (one running per location, enforced) + Action follow-up | **Reusable** |
| Reply to reviews | Reply generation, approval and publish, reconcile-before-write, `AUTO_4_5` consent | **Reusable** |
| Publish posts | Post generation, approval, publish, schedule, series, verification | **Reusable** |
| Upload photos | `GmbLocationPhotoService` + `LocationPhotoPublisher` (categories excl. PROFILE/COVER) | **Reusable** (flag off) |
| Owner facts | Business context + owner services | **Reusable** |
| AI providers | `sendlo_ai.ProviderRouter` + central provider configuration | **Reusable** |
| AI output validation patterns | `audit/ai.py` validators, `reply_validation.py`, `post_validation.py` | **Reusable pattern**; new fix-specific rules needed |
| Ambiguous-write handling | `PUBLISH_UNKNOWN` (posts), UNKNOWN (photos), reconcile (replies) | **Reusable pattern** |
| Worker claim/lease | `gmb_audit_worker` claim token + TTL + max attempts | **Reusable pattern** |
| Rate limiting | `sendlo_shared.redis.rate_limit` | **Reusable** |
| Encryption, auth, envelope, logging | shared-lib | **Reusable** |
| Places (competitors) | `places_client.py` + Redis daily budget | **Exists, off, no caller.** Not recommended for v1 |

---

## 4. Gaps in the current implementation

| Gap | Classification |
|---|---|
| `locations.patch` client method (description, serviceItems, hours, phone, website, service area) | **New backend** |
| `locations.updateAttributes` client method | **New backend** |
| Place Action Links create/patch | **New backend** |
| PROFILE/COVER photo upload (extend GMB-PHOTOS-1 categories, with a "replaces the current one" warning) | **Small enhancement** |
| Fix proposal, approval, execution and verification model and worker | **New backend** |
| AI value-proposal prompts and validators (description, service descriptions) | **New backend** |
| Consent record per approval | **New backend** |
| Per-location write serialisation (Google: 10 edits/min per profile) | **New backend** |
| Action Center "Fix" UI (preview, diff, edit, approve, progress, retry) | **New frontend (web)** |
| Audit, findings and Action Center screens on mobile | **New frontend (mobile)** — none exist |
| Photo upload UI on web | **New frontend (web)** — mobile has it, web does not |
| Notifications (fix failed, audit complete) | **New backend** — gmb has no API-side event publisher (owner decision: no outbox) |
| Admin monitoring | **New backend + admin frontend** |
| AI token/cost tracking for audits and fixes | **Small enhancement**. Replies and posts already store `prompt_tokens`/`completion_tokens` per attempt; audits store only provider/model |
| Website content analysis | **New backend + legal decision** (SSRF, prompt injection, robots/ToS) |
| Search volume, rankings | **External dependency** (Google Ads Keyword Planner or third-party). **Not feasible now** |
| Competitor comparison | **External dependency** (Places API, cost + ToS), off today |

---

## 5. GMB audit capability matrix

Classification key:

1. Directly verifiable through the Google API
2. Verifiable from Sendlo's own stored data
3. Requires external website analysis
4. Requires third-party data
5. AI inference only
6. Not currently technically possible

"Exists" lists today's check IDs. *Italic* items are proposed additions.

### A. Business identity

| Item | Class | Exists | Notes |
|---|---|---|---|
| Business name set | 1 | PRF_001 | |
| Name stuffing | 1 + heuristic | RSK_007 (PARTIAL only, never gates) | Flags for owner review; never auto-fixed |
| Name vs Sendlo name | 1 + 2 | PRF_017 | |
| Primary category | 1 | CAT_001 | |
| Additional categories | 1 | CAT_002, CAT_003 | Google: "fewest number of categories" — never push for more categories as such |
| Category vs owner's description | 1 + 2 | CAT_004 (heuristic) | |
| *Category relevance to actual services* | 1 + 5 | — | AI may suggest **one** candidate additional category only from Google's category list and owner-confirmed services; the suggestion is labelled unverified |
| Description present, length, no links/contacts, no promo | 1 | PRF_002–005 | |
| Address complete | 1 | PRF_011, PRF_012 | Correctness of the address: 6 (only the owner knows) |
| Service areas | 1 | PRF_013, PRF_014 | |
| Phone set / plausible | 1 | PRF_006, PRF_007 | Whether it actually reaches the business: 6 |
| Website set / HTTPS / own domain | 1 | PRF_008–010 | Website reachable: 3 (Sendlo never opens links today) |
| Opening hours set, well-formed, consistent | 1 | HRS_001–003, HRS_007 | Whether the hours are *true*: 6 |
| Special hours | 1 | HRS_004, HRS_005 | Which holidays apply: AI may suggest dates; the owner confirms |
| More hours | 1 | HRS_006 | |
| Attributes set / coverage | 1 | ATT_001–008 | Attribute *truth*: owner only |
| Opening date | 1 | PRF_015 | |
| Booking/action links | 1 | ACT_001–004 | Link works: 3 |

### B. Products and services

| Item | Class | Exists | Notes |
|---|---|---|---|
| Missing services | 1 (Google category catalogue) + 2 (owner services) | SVC_001–003, SVC_008 | Candidates come **only** from Google's `serviceTypes` and the owner's Sendlo services |
| Incomplete service descriptions | 1 | SVC_004, SVC_005 | |
| Duplicates | 1 | SVC_006 | Google also de-duplicates automatically |
| Service relevance | 1 + 5 | CAT_005, SVC_009, REL_006 | REL_006 uses review text: heuristic |
| Category mismatch | 1 | CAT_005 | |
| Products (Product Catalog) | **6** | — | No public API for the Products section of the profile. Structured services and posts are the supported channels |
| Prices | 1 | SVC_010 | Price values: owner only |

### C. Local SEO

| Item | Class | Exists | Notes |
|---|---|---|---|
| Search terms customers used | 1 (Performance API) | KWD_001–004 | Impressions per month range; thresholded counts; **no positions, no volume**. Needs `GMB_AUDIT_PERFORMANCE_ENABLED=true` |
| Search terms reflected on the profile | 1 | REL_007 | |
| Description mentions what / where / services | 1 | REL_001–003 | |
| Posts mention services / area | 1 | REL_004, REL_005 | |
| *Service + location phrase suggestions* | 1 + 2 + 5 | — | See §9. AI-phrased; each phrase carries provenance |
| Website consistency (NAP on site) | 3 | — | New fetcher needed |
| Local landing page opportunities | 3 + 5 | — | Advice only; Sendlo does not control the website |
| Geographic relevance | 1 | REL_002, REL_005, PRF_014 | |
| Competitor comparison | 4 (Places API) | — | Client exists, off. Ratings and categories of nearby places only; **never a ranking** |
| Search volume / demand / ranking position | **6** (without a paid external source) | — | Explicitly banned in copy by the validator today |

### D. Reviews

| Item | Class | Exists |
|---|---|---|
| Unanswered reviews (all, negative, old negative, recent positive) | 1 | REV_006–010 |
| Response delay | 1 | REV_011 |
| Response quality (short, copy-paste, contact details, rejected by Google, pending) | 1 | REV_012, 013, 017–019 |
| Sentiment patterns / recurring complaints | 1 (text) + 5 (themes) | REV_021 + AI `review_themes` (privacy-screened, allegations neutralised) |
| Trends, rating, share of negative | 1 | REV_001–005, REV_014–016 |
| Edited reviews after a reply | 1 | REV_020 |

### E. Photos

| Item | Class | Exists | Notes |
|---|---|---|---|
| Logo / cover present | 1 | PHO_003, PHO_004 | Google: `LOGO` is a deprecated alias of `PROFILE` |
| Gallery completeness by category | 1 | PHO_005–007 | Only Google's **tags**; untagged photos are reported as such |
| Freshness / activity | 1 | PHO_008, PHO_009 | |
| Resolution | 1 | PHO_010 | |
| Owner vs customer photos | 1 | PHO_011 | |
| Image *quality* / content | 5 (vision model) | — | Not recommended v1: cost, privacy (customer photos show people), and low decision value |
| Outdated images (shows the old storefront) | 6 | — | Not detectable reliably |

### F. Profile completeness and maintenance

| Item | Class | Exists |
|---|---|---|
| Missing information | 1 | across PROFILE/HOURS/ATTRIBUTES |
| Google-made changes awaiting review | 1 | RSK_005, RSK_012 |
| Duplicate profile indicator | 1 | RSK_004 (`metadata.duplicateLocation`) |
| Verification / ownership actions | 1 | RSK_003, RSK_010, RSK_011, VER_001 |
| Suspended / disabled | 1 (partial) | `metadata` flags + `canOperateLocalPost` (RSK_006). There is no explicit "suspended" field; class 6 for the reason |
| Closed status | 1 | RSK_001, RSK_002 |
| Sendlo sync health / scope | 2 | RSK_008, RSK_009 |

**Conclusion:** the audit side needs **no new checks** to start auto-fix. The gaps are the website (3), external
data (4) and items that are not possible today (6).

---

## 6. Google API capability and policy matrix

All writes use scope `https://www.googleapis.com/auth/business.manage` (already granted). Quotas (Google):

- Business Information API: 300 QPM per project, 10,000 Update Location requests per day.
- **10 edits per minute per Business Profile, which cannot be increased.**
- 429 means quota exceeded.

Edits may be **held for review**: Google says it reviews changes before they go live, and the Location resource
exposes `metadata.hasPendingEdits`. A 200 response from Google therefore does **not** mean the change is live.

Execution classes:

- **A:** automatic without further approval
- **B:** explicit per-change approval
- **C:** manual action outside Sendlo
- **D:** unsupported

| Action | Endpoint | Fields / method | Limits & notes | Verify by | Sendlo today | Class (v1) |
|---|---|---|---|---|---|---|
| Business description | `PATCH mybusinessbusinessinformation/v1/locations/{id}?updateMask=profile.description` (`validateOnly` supported) | `profile.description` | ≤ 750 chars (Google help); no URLs/HTML; no promotions or prices | Read-back `locations.get` mask `profile,metadata`; then re-audit PRF_002–005 | **Missing** | **B** |
| Services | same, `updateMask=serviceItems` | **Replaces the whole list.** Structured (`serviceTypeId`, description ≤ 300) or free-form (`category` + label; name ≤ 140, description ≤ 250 recommended) | Read-modify-write; Google de-duplicates | Read-back `serviceItems`; re-audit SVC_* | **Missing** | **B** |
| Regular hours | same, `updateMask=regularHours` | `periods[]` | Some business types should not show hours | Read-back | **Missing** | **B** (owner-entered values only) |
| Special hours | `updateMask=specialHours` | each period < 24 h; needs regular hours | | Read-back | **Missing** | **B** (owner-entered) |
| More hours | `updateMask=moreHours` | `hoursTypeId` from `categories:batchGet` | | Read-back | **Missing** | **B** (owner-entered) |
| Attributes | `PATCH .../locations/{id}/attributes?attributeMask=attributes/{a}` | only masked attributes change | Owner facts | `getAttributes` | **Missing** | **B** (owner answers) |
| Phone | `updateMask=phoneNumbers` | primary + up to 2 additional; both fields must be set | Must connect to the location; no premium or redirect numbers | Read-back | **Missing** | **B** (owner-entered) |
| Website | `updateMask=websiteUri` | | No redirecting URLs | Read-back | **Missing** | **B** (owner-entered) |
| Service area | `updateMask=serviceArea` | ≤ 20 places; `regionCode` immutable | | Read-back | **Missing** | **B** (owner-entered) |
| Additional category (add one) | `updateMask=categories` | **primary and additional must both be sent**; cannot be updated individually | Google may reject category edits; "as few categories as possible" | Read-back; `getGoogleUpdated` | **Missing** | **B, high risk.** Defer past v1 |
| Primary category | same | | High risk of rejection, re-review, or a change to "the nature of the business" | | | **C** |
| Business name | `updateMask=title` | | Google: may require re-verification; unnecessary info "could result in suspension" | | | **C** (never AI-proposed) |
| Address | `updateMask=storefrontAddress` | ≤ 5 lines | Can trigger re-verification | | | **C** |
| Open/closed status | `updateMask=openInfo` | | Business-critical | | | **C** |
| Booking/order links | Place Actions v1 `placeActionLinks.create/patch` | `uri` + `placeActionType` unique per location; one preferred per type | Types limited to what Google lists for the location | `placeActionLinks.list` | **Missing** (read only) | **B** (owner URL) |
| Gallery photo | v4 `media:startUpload` → bytes → `media.create` | categories EXTERIOR, INTERIOR, PRODUCT, … | ≥ 250 px short edge, ≥ 10 KB; no idempotency key | `media.get` / re-audit | **Exists** (flag off) | **B** (owner's own photo) |
| Profile (logo) / cover photo | same, category `PROFILE` / `COVER` | One per location; size rule exempt | Replaces the current one | `media.list` | **Missing** (excluded) | **B** |
| Review reply | v4 `PUT …/reviews/{r}/reply` | `comment` | Blind overwrite (reconciled first); Google moderation can take up to 30 days | `reviews.get` | **Exists** | **B**; **A** only under the existing `AUTO_4_5` consent |
| Local post | v4 `localPosts.create/patch/delete` | | | `localPosts.get` | **Exists** | **B**; **A** under the existing series auto-approval consent (flag off) |
| Accept/reject Google-made updates | — | | Google: "may not use the Business Profile APIs to automatically revert changes made by Google" | | | **C** (owner reviews in the GBP dashboard) |
| Verification | Verifications API | | Google: "can only be initiated by a direct request from the owner" | | read only | **C** |
| Duplicate / suspension / reinstatement | — | | | | | **C** |
| Q&A | — | Q&A API discontinued 2025-11-03 | | | | **D** |
| Remove or flag reviews; delete customer photos | — | | | | | **D** |
| Products section | — | No API | | | | **D** |

**Policy rules adopted for the design** (Google, Business Profile APIs policies and representation guidelines):

- Automated edits need the user's **prior specific and express consent**. Approval must be an explicit, logged act
  bound to the exact value. A blanket "I agree" at sign-up does not qualify.
- Replies on behalf of a client require their authorization. This is already satisfied by the reply workflow and
  `AUTO_4_5` consent.
- **Never auto-revert Google's changes.**
- **Never put keywords, locations or taglines in the name, categories or address.**
- Descriptions contain no links, no promotions or prices, and nothing irrelevant.
- Photos must represent the real business. **AI-generated images (the post image feature) must never be uploaded
  as business photos.**
- Reviews: no gating, no incentives, no requested content, no "reviews not based on genuine experience".

---

## 7. AI auto-fix architecture

### 7.1 Principle (already established in this codebase; kept)

> **LLMs propose text; deterministic code decides what is allowed, what is sent, and to which field.**

- The LLM never calls Google, never sees tokens, never chooses an `updateMask`, and never decides approval.
- Each fix kind has a fixed, code-defined field allow-list. The LLM output is a JSON value for that kind only.
- **Facts are never generated.** Hours, phone, website, address, attributes, prices, links and photos come from the
  owner (a form, or an existing Sendlo fact) or from Google. The AI may only explain what is missing.
- AI-written values are limited to **prose**: business description, service descriptions, review replies (exists)
  and post text (exists).

### 7.2 Fix kinds and how each finding maps

| Fix mode | Meaning | Examples |
|---|---|---|
| `AI_PROPOSAL` | AI drafts a value from verified facts; the owner edits and approves; Sendlo writes | PRF_002/003/005 description; SVC_004/005 service descriptions |
| `OWNER_INPUT` | Sendlo shows a form (pre-filled from Google); the owner enters facts and approves; Sendlo writes | HRS_*, ATT_*, PRF_006/008/013, ACT_001 |
| `GUIDED_EXISTING` | Deep link into an existing Sendlo workflow | REV_* → replies; PST_* → posts/series; PHO_* → photo upload |
| `MANUAL_OUTSIDE` | Instructions plus a link to the GBP dashboard; status tracked by the owner | RSK_*, name, primary category, address, Google updates, verification |
| `NONE` | Observed or informational only | PER_*, KWD_001/003/004 |

This mapping is a static table in code next to the catalogue, like `SENDLO_ACTIONS`. It is not an AI decision.

### 7.3 Model (extends, does not replace, `gmb_audit_actions`)

```
gmb_audits ──(follow-up)──► gmb_audit_actions (existing: one live per user+location+check)
                                   │ 1
                                   │ 0..n  (one ACTIVE at a time)
                                   ▼
                            gmb_audit_fixes  (new: proposal → approval → execution → read-back)
                                   │ 1..n
                                   ▼
                            gmb_audit_fix_events (new: append-only log, no content)
```

Mapping of the statuses proposed in the brief to this design:

| Brief status | Where it lives |
|---|---|
| DETECTED | action `status=OPEN` (exists) |
| ANALYZING | fix `GENERATING` |
| RECOMMENDED / AWAITING_APPROVAL | fix `PROPOSED`. Merged: in v1 every write needs approval, so two states would always move together |
| APPROVED | fix `APPROVED` (queued) |
| EXECUTING | fix `EXECUTING` |
| VERIFYING | split into `ACCEPTED_PENDING_GOOGLE` (Google returned 200 but `hasPendingEdits`) and the read-back check |
| RESOLVED | fix `APPLIED` (read-back matches) **and** action `verification=VERIFIED_FIXED` after re-audit (exists) |
| PARTIALLY_RESOLVED | action stays open with the finding `last_outcome=PARTIAL` (exists). Not a fix state |
| FAILED / REJECTED / CANCELLED | fix terminal states |
| MANUAL_ACTION_REQUIRED | a **fix mode** (`MANUAL_OUTSIDE`), not a status |

**Added states** (needed for safety):

- `STALE`: Google's current value changed since the proposal. Re-approval is required, never overwritten.
- `UNKNOWN`: an ambiguous write outcome. It is reconciled by reading Google, never blindly retried.
- `EXPIRED`: a proposal not approved within N days, or whose Content retention ended.
- `SUPERSEDED`: a newer proposal replaced it.

```
GENERATING ─► PROPOSED ─► APPROVED ─► EXECUTING ─► APPLIED
     │           │  ▲          │           │  └──► ACCEPTED_PENDING_GOOGLE ─► APPLIED | REVERTED_BY_GOOGLE
     ▼           │  └─(edit)   ▼           ├──► UNKNOWN ─(reconcile read)─► APPLIED | APPROVED(retry) | FAILED
  FAILED        ▼          CANCELLED       ├──► STALE (precondition changed) ─► new proposal
             REJECTED / EXPIRED / SUPERSEDED└──► FAILED (definitive 400 / permission / max attempts)
```

### 7.4 Proposal generation

**Input** (built deterministically). Values only from:

- Google's current profile values (`locations.get` at generation time);
- Google's category service catalogue;
- the owner's business context (name, category, description, tone, language, forbidden topics, preferred phrases);
- owner services;
- the observed search terms (optional; §9).

**Never in the input:** review text. It is not needed for a description, and leaving it out removes the main injection
vector. Also never: tokens, Google resource ids, reviewer data.

**Output:** a strict JSON schema per kind, for example `{ "description": str, "used_facts": [fact_id], "notes": str }`.

**Validator** (deterministic; a failure is retried on exactly one more provider, then the fix becomes `FAILED` with a
reason; the owner can still write their own text):

- length ≤ 750 (description) or ≤ 300 (service description);
- no URL, email or phone (the PRF_004 patterns); no promotional terms or excessive capitals (PRF_005 rules);
- **fact grounding:** every service, place name, number, year, award, certification or price mentioned must
  resolve to a supplied fact id. Unknown proper nouns and numbers reject the proposal (the audit number-grounding
  pattern);
- no ranking or SEO-guarantee language (existing ban list);
- forbidden topics from business context are absent;
- language matches the profile/context language;
- **anti-stuffing:** the locality appears at most twice, and no phrase of three or more words repeats.

**Confidence** is deterministic, not model-reported: share of fact-grounded sentences, plus validator warnings.

### 7.5 Approval

- `POST /fixes/{id}/approve` carries `expected_version`, the SHA-256 of the exact value the owner saw
  (`approved_value_hash`) and `consent: true`.
- Stored per approval: `approved_by` (user id), `approved_at`, `consent_text_version`, the approved value and the
  hash. This is the "prior specific and express consent" record.
- An owner edit after approval resets the fix to `PROPOSED`.

### 7.6 Execution (worker)

1. Claim (conditional UPDATE, claim token, TTL). At most **one EXECUTING fix per location** (partial unique index):
   this serialises per-profile edits and respects 10 edits/min.
2. Re-check: location still owned and enabled, account connected, scope includes `business.manage`, user not
   restricted, profile verified (`hasVoiceOfMerchant`), and no FAILED critical risk (closed or suspended profile).
3. **Precondition:** re-read only that field. If its hash differs from `before_hash`, the fix becomes `STALE`.
4. Optional `validateOnly=true` dry run (cheap; catches field errors without an edit).
5. `PATCH` with the code-defined `updateMask`. Mark `google_request_started_at` before sending.
6. Outcomes:
   - 200 → read-back;
   - 400/422 → `FAILED` (definitive, with field paths);
   - 429 → re-queue with `retry_after`;
   - 401 → one forced refresh (existing pattern);
   - `invalid_grant` → `FAILED google_auth_failed` (account retired by the fix branch);
   - timeout/5xx after sending → `UNKNOWN`.
7. `UNKNOWN` reconciliation: re-read. If the new value is present, `APPLIED`. If the old value is present, the PATCH
   is safe to repeat because PATCH is idempotent (unlike `media.create`), so it is re-queued within attempt limits.
   Anything else becomes `STALE`.

### 7.7 Verification (three levels, always shown separately in the UI)

1. **Google accepted:** the PATCH returned 200.
2. **Applied:** read-back equals the approved value and `metadata.hasPendingEdits` is false. If edits are pending,
   the fix becomes `ACCEPTED_PENDING_GOOGLE` and is re-checked on a backoff for up to 30 days. If Google changes it
   (`getGoogleUpdated` diff), the fix becomes `REVERTED_BY_GOOGLE`, and Sendlo **does not re-apply it automatically**.
3. **Fixed:** the next audit passes the check, so the action becomes `VERIFIED_FIXED`. This mechanism exists. After
   `APPLIED`, Sendlo queues a re-audit (subject to the one-running-audit rule and the 5/min limit).

### 7.8 Audit history

- Kept as today: audits and actions follow result retention.
- New: `gmb_audit_fix_events` records transitions only (who, when, code), with no Google values. It can therefore
  outlive the Content window if the pending result-retention decision allows it.

---

## 8. Action Center product design

### 8.1 Workflow (web first)

1. **List:** existing views (open / completed / dismissed / fixed). Each card adds a **fix badge**: "Sendlo can fix
   this", "Fix in Sendlo" (deep link), "Do this in Google", or "Info".
2. **Detail:** issue, why it matters (catalogue text and AI narrative while evidence is retained), and evidence.
3. **"Fix with AI"** (AI_PROPOSAL) or **"Update"** (OWNER_INPUT) opens the proposal panel:
   - side-by-side **current vs proposed**, with a character count and validator warnings;
   - the facts used, plus "Sendlo did not verify: …" for anything inferred;
   - editable text and "Regenerate" (rate-limited);
   - a consent checkbox: *"Publish this exact text to my Google Business Profile."*
4. **Progress:** Queued → Sending to Google → Waiting for Google review → Live → Verified by audit.
5. **Failure copy** per code. Examples:
   - "Google rejected the change: description contains a link";
   - "Your profile changed on Google since this was prepared — review the new version";
   - "Google connection expired — reconnect".
6. **Retry** for retryable failures, and **Regenerate** for STALE.
7. **Manual resolution:** the existing COMPLETED/DISMISSED states.
8. **Re-audit** after fixes: an existing endpoint, offered automatically after `APPLIED`.

### 8.2 Batch

- **Batch approve:** select several `PROPOSED` fixes of the same location. Each still carries its own value hash, so
  consent stays per value.
- The worker runs them serially per location. Fixes on different fields of the same location may be merged into one
  PATCH (a combined `updateMask`) to save edits. **Defer the merge to a later phase.** Serial execution at well under
  10/min is simpler and enough.
- **"Batch auto-fix"** = generate proposals for every eligible AI_PROPOSAL item, then batch approve. There is no batch
  execution without per-item consent in v1.

### 8.3 Admin monitoring (later phase)

- Read-only `/internal/gmb/fixes/stats` (counts by status, kind and failure code; provider/model token totals) behind
  the existing service-credential/admin dependency. No content, no business names.
- Per-user fix history is visible to support only through the existing admin RBAC.

### 8.4 Mobile

Mobile has no audit screens. Recommended order:

1. read-only audit summary + Action Center list with status changes;
2. proposal review and approve.

Reuse the web contracts. Mobile already has photo upload, so GUIDED_EXISTING links for photos work there first.

### 8.5 Before/after comparison

- "Before" is Google Content, so it is shown only while retained (≤ 30 days; §8.6). After that the UI says
  "previous value no longer stored (Google 30-day rule)".
- "After" is the owner-approved text.

### 8.6 Retention constraint on snapshots and rollback

- `before_value` is Google Content. Store it with `content_expires_at` = fetch time + ≤ 30 days, and clear it
  afterwards, keeping only the hash. The existing sweeps follow this pattern.
- **Rollback** = a new fix proposing the stored `before_value`, which needs approval like any other change. It is
  available only while the snapshot exists. There is **no automatic rollback**.
- Whether the owner-approved `approved_value` counts as Google Content once published is a **legal/product decision
  (D4)**. The conservative default is to clear it with the snapshot.

---

## 9. Local SEO keyword engine

### 9.1 Data sources, honestly classified

| Source | What it gives | Class | Available |
|---|---|---|---|
| Performance API `searchkeywords.impressions.monthly` | Real search terms that showed this profile, with monthly-range impression counts (thresholded below a minimum) | Google-observed | Yes. **Needs `GMB_AUDIT_PERFORMANCE_ENABLED=true`** (production value unknown) |
| `categories:batchGet` serviceTypes | Google's standard services for the categories | Google | Yes |
| Profile locality, service-area places | Where the business is | Google | Yes |
| Owner services, business context | What the business really does | Sendlo (owner) | Yes |
| Website text | Owner's own phrasing | External site | **No** (new fetcher) |
| Places API nearby places | Competitor categories and ratings | Third-party Google product | Client exists, off |
| Search volume, difficulty, rank | Demand | Google Ads Keyword Planner (`adwords` scope + developer token) or a paid third party | **Not available.** Ads work is unapproved (AGENTS.md §13) |

### 9.2 Generation

1. **Candidate set** (deterministic): (owner services ∪ owner-confirmed category service types) × (locality ∪
   service-area places), plus observed non-brand search terms.
2. **AI step:** natural phrasing, grouping by intent (service, "near me", urgent, price-seeking) and de-duplication.
   The AI **cannot add a service or place that is not in the candidate set**; the validator enforces this.
   Landmarks ("near Badlapur station") are allowed only if the owner supplied them.
3. Each phrase carries **provenance**:
   - `GOOGLE_OBSERVED` (with the thresholded count, and never a volume);
   - `PROFILE_DERIVED`;
   - `AI_PHRASING` (unverified, labelled "suggestion").
4. The UI says plainly: *"Sendlo does not know how many people search for these phrases or where you rank."*

### 9.3 Where phrases are used

| Field | Use | Guard |
|---|---|---|
| Business description | Natural mention of the main service and locality | Anti-stuffing validator (§7.4) |
| Service descriptions | Describe each service; locality optional, once | SVC_007 already flags locality in service **names** |
| Posts | Topic hints for the existing post topic selection | Existing post validation |
| Website | Advice only ("consider a page about root canal treatment in Badlapur") | Sendlo never writes the website |
| **Name, categories, address, service names** | **Never** | Hard rule |

### 9.4 Classification

The observed-terms part reuses existing data (**small enhancement**). Phrase generation is **new backend** (one
prompt + validator). Website and volume are **external dependencies**, not v1.

---

## 10. Proposed database schema (gmb schema, additive migration only)

### 10.1 `gmb_audit_fixes`

| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| user_id | uuid not null | owner |
| gmb_location_id | uuid FK → gmb_locations ON DELETE CASCADE | |
| action_id | uuid FK → gmb_audit_actions ON DELETE SET NULL | the action may expire before the fix history does |
| source_audit_id | uuid FK → gmb_audits ON DELETE SET NULL | |
| check_id | varchar(32) | |
| fix_kind | varchar(32) | `DESCRIPTION`, `SERVICE_ITEMS`, `REGULAR_HOURS`, … (code allow-list) |
| mode | varchar(16) | `AI_PROPOSAL` / `OWNER_INPUT` |
| status | varchar(24) | §7.3 |
| version | int | optimistic concurrency for owner edits |
| risk_level | varchar(8) | LOW / MEDIUM / HIGH (static per kind) |
| proposal_source | varchar(12) | `AI` / `TEMPLATE` / `OWNER` |
| ai_provider, ai_model, prompt_version | varchar | |
| prompt_tokens, completion_tokens | int null | cost tracking |
| confidence | real null | deterministic (§7.4) |
| reason_code | varchar(32) | why the change helps (catalogue-linked) |
| evidence_refs | jsonb | finding ids and fact ids only, **no values** |
| update_mask | varchar(256) | set by code from `fix_kind` |
| before_value | jsonb null | **Google Content**; cleared at `content_expires_at` |
| before_hash | char(64) | precondition; kept |
| proposed_value | jsonb null | AI/template output |
| approved_value | jsonb null | what the owner approved (D4 retention) |
| approved_value_hash | char(64) null | |
| approved_by, approved_at, consent_text_version | | consent record |
| idempotency_key | varchar(64) unique null | client `Idempotency-Key` on create/approve |
| claim_token, claimed_at, attempt_count, next_attempt_at | | worker lease (audit-worker pattern) |
| google_request_started_at | timestamptz null | marks "write may have happened" |
| google_result_code | varchar(32) null | value-free (`OK`, `INVALID_ARGUMENT`, …) |
| failure_code | varchar(48) null | |
| applied_at, readback_checked_at, pending_google_until | timestamptz null | |
| content_expires_at | timestamptz null | |
| created_at, updated_at, completed_at | | |

**Indexes:**

- `uq_gmb_audit_fixes_active_action`: unique (action_id) where status not terminal. One active fix per action.
- `uq_gmb_audit_fixes_executing_location`: unique (gmb_location_id) where status = 'EXECUTING'. Serialises Google
  edits per profile.
- `(status, next_attempt_at)`: worker poll.
- `(user_id, gmb_location_id, created_at desc)`: lists.
- `(content_expires_at)`: sweep.

### 10.2 `gmb_audit_fix_events` (append-only)

Columns: `id, fix_id FK CASCADE, from_status, to_status, actor (OWNER|WORKER|SYSTEM), code, created_at`. No content.

### 10.3 Deliberately not proposed

Each item below was cut as speculative (no current driver):

- An "automation policy" table: there is no automatic profile execution in v1.
- A generic "tool registry" or execution framework: there are only a handful of fix kinds, so a code table is enough.
- A cross-service "AI cost" service.
- A new microservice or schema.
- Event-driven fan-out.
- Per-field rollback tables.

### 10.4 Scale

Live actions are ≤ ~100 per location (unique per check). 1,000 locations × 100 actions × a few fixes each is about
10⁵–10⁶ rows. That is trivial for Postgres with the indexes above. Audits store ~135 findings per run in JSONB, as
today. Per-business isolation comes from `user_id` and location keys on every query.

---

## 11. API endpoint design

These are new endpoints, all under `/api/v1`, using the standard envelope, the ownership join (404 for foreign ids)
and rate limits. Existing endpoints are unchanged; additive fields only.

| Method | Path | Body / notes | Codes |
|---|---|---|---|
| GET | `/gmb/actions`, `/gmb/actions/{id}` (existing) | **Additive** `fix: {mode, kind, available, reason, deep_link, active_fix_id}` | |
| POST | `/gmb/actions/{id}/fixes` | Starts a proposal (`AI_PROPOSAL`) or opens a form draft (`OWNER_INPUT`, body = owner values). `Idempotency-Key` | 202 / 201; 409 `FIX_NOT_AVAILABLE`, `FIX_ALREADY_ACTIVE`, `ACCOUNT_DISCONNECTED`, `PROFILE_NOT_VERIFIED`; 429 |
| GET | `/gmb/fixes/{id}` | Status, `progress`, before (while retained), proposed, approved, validator warnings, facts used, failure | 404 |
| GET | `/gmb/locations/{id}/fixes?status=&page=` | History | |
| PUT | `/gmb/fixes/{id}` | Owner edits `{value, expected_version}`; re-validated | 409 `VERSION_CONFLICT`, `FIX_NOT_EDITABLE`; 422 `VALUE_INVALID` (with rule codes) |
| POST | `/gmb/fixes/{id}/regenerate` | New AI proposal (supersedes) | 429 |
| POST | `/gmb/fixes/{id}/approve` | `{expected_version, approved_value_hash, consent: true}` | 202; 409 `VERSION_CONFLICT`, `VALUE_CHANGED`; 422 `CONSENT_REQUIRED` |
| POST | `/gmb/fixes/{id}/reject` | `{reason?}` | |
| POST | `/gmb/fixes/{id}/cancel` | Only before EXECUTING | 409 `FIX_ALREADY_EXECUTING` |
| POST | `/gmb/fixes/{id}/retry` | Retryable FAILED only; STALE → use regenerate | 409 `NOT_RETRYABLE` |
| POST | `/gmb/fixes/batch-approve` | `{items: [{fix_id, expected_version, approved_value_hash}], consent: true}`; ≤ 20 items; per-item results | 207-style per-item result list in `data` |
| GET | `/gmb/locations/{id}/keyword-suggestions` | Later phase (§9); provenance on each phrase | 409 `PERFORMANCE_UNAVAILABLE` (partial result allowed) |

Polling contract: the client polls `GET /gmb/fixes/{id}` until `is_terminal` or `ACCEPTED_PENDING_GOOGLE`, the same
pattern as audits.

Per the delivery rules, **every new public endpoint ships with integration tests**.

---

## 12. Worker and queue design

- **One new process `gmb-fix-worker`** (same image, new compose entry, the `location_photo_worker` pattern). The
  audit worker stays read-only by design.
- Responsibilities, each a step in one polling loop:
  1. generate proposals (`GENERATING`);
  2. execute approved fixes;
  3. reconcile `UNKNOWN`;
  4. re-check `ACCEPTED_PENDING_GOOGLE` on backoff (1 h, 6 h, 24 h, then daily to 30 days);
  5. sweep expired snapshots;
  6. queue the post-apply re-audit.
- **No RabbitMQ.** DB claims with `FOR UPDATE SKIP LOCKED` plus a claim token, as in the existing workers.
- **Recovery:** a claim older than its TTL is re-claimed. If `google_request_started_at` is set, the fix goes to
  `UNKNOWN` reconciliation and is never blindly re-sent.
- **Limits** (new settings, all off by default):
  - `GMB_FIX_ENABLED=false`
  - `GMB_FIX_MAX_ATTEMPTS=3`
  - `GMB_FIX_CONCURRENCY=2`
  - `GMB_FIX_PROPOSAL_RATE_LIMIT_PER_MINUTE`
  - `GMB_FIX_PENDING_RECHECK_MAX_DAYS=30`
  - `GMB_FIX_AI_PROVIDER` (template | remote, mirroring `GMB_AUDIT_AI_PROVIDER`)
- **Google quota:** one EXECUTING fix per location (index) plus a Redis per-location token bucket at ≤ 6 edits/min,
  leaving headroom under Google's 10. Project-wide 300 QPM is not a concern at current scale (one connected account
  in production).

---

## 13. Security and authorization

| Requirement | Design |
|---|---|
| Audit only authorized Google accounts | Existing: audits require an owned location with a connected account (`POST /gmb/audits` returns 404 for foreign ids) |
| Execute only on authorized locations | Ownership join at create, edit and approve. **Re-checked inside the worker at execution time**, because ownership can change between approval and execution (disconnect, account deletion) |
| JWT ownership | `get_current_user_id` dependency; `user_id` is never taken from the body |
| OAuth token security | Existing `EncryptedString`; tokens never logged, never in prompts, never in API responses or events |
| Admin access | Read-only internal stats behind the existing service credential + admin RBAC; no content |
| Worker authorization | The worker acts only on `APPROVED` rows with a valid consent record and re-checks owner, account and scope |
| Prompt injection | No review or website text in fix prompts in v1. Only owner and Google profile fields, which are still treated as data: delimited and schema-bound. The output is a value for one code-defined field, so an injected "change the phone number" instruction has no channel to act |
| AI output validation | §7.4. Deterministic; a failure means no proposal rather than a degraded one |
| Tool execution restrictions | No tool calling. The LLM returns JSON; code maps `fix_kind` → `updateMask` |
| Sensitive logging | Existing `log_privacy` rules: ids and codes only; no Google values, no review text. New logs must be tested at DEBUG, as the audit logs are |
| Account restriction | Use gmb's `account_restriction_snapshot`: restricted users cannot create or approve, and the worker skips their fixes |
| Account deletion | Fix tables must join the existing gmb purge (`internal_users` purge) and location cascade. **The account-deletion saga must be updated in the same change** |

---

## 14. Testing strategy

Tools in use today: `tests/fake_google_client.py`, `respx`-mocked HTTP, and throwaway `gmbtest-*` containers. About
91 pre-existing environment failures exist on Windows, so CI is the reference.

| Scenario | Level | Expected |
|---|---|---|
| Full audit → actions → description proposal → approve → apply → re-audit → VERIFIED_FIXED | Integration | End-to-end states and events |
| Partial API availability (Performance 403, attributes fail) | Unit + integration | Fix modes that depend on a missing source become `available: false` with a reason |
| Missing `business.manage` scope | Integration | 409 on create; worker FAILED `scope_missing` |
| AI provider failure / invalid output | Unit | One more provider, then FAILED `ai_unavailable`; the owner can still type a value |
| AI invents a service, a number, or a URL | Unit (validator corpus) | Rejected with rule codes |
| Owner rejects / edits after approval | Integration | REJECTED; edit resets to PROPOSED, so the old approval hash is invalid |
| Batch approve with one stale item | Integration | Others proceed; the stale one is STALE |
| Duplicate approve / double click / two tabs | Integration (concurrent) | One execution; the second request gets 409 or an idempotent replay |
| Google 429 | Unit | Re-queued with `retry_after`; attempt counted |
| Google 400 with field path | Unit | FAILED definitive, field surfaced |
| Token expiry mid-execution (401) | Unit | One forced refresh, one retry |
| `invalid_grant` during execution | Unit | FAILED `google_auth_failed`, account retired, no retry loop |
| Concurrent edit on Google between proposal and execution | Integration | STALE, no write |
| Timeout after PATCH sent | Unit | UNKNOWN → reconcile read → APPLIED or re-queue |
| Worker crash after `google_request_started_at` | Integration | Reclaimed into reconciliation, never re-sent blind |
| `hasPendingEdits` true | Unit | ACCEPTED_PENDING_GOOGLE; re-check schedule; Google changes the value → REVERTED_BY_GOOGLE, no re-apply |
| Re-audit after a fix | Integration | Action VERIFIED_FIXED; a failure keeps STILL_DETECTED |
| Cross-account access (A reads, edits or approves B's fix) | Integration | 404 everywhere |
| Ownership lost between approve and execute | Integration | Worker FAILED `location_unavailable` |
| Content retention sweep | Integration | `before_value` cleared at expiry, hash kept |
| Logging privacy | Unit (DEBUG) | No Google values, no tokens |
| `serviceItems` read-modify-write keeps existing items | Unit | Only the approved additions and edits differ |
| **No live Google writes in CI** | Policy | All writes against fakes; live verification only on a Sendlo-owned test profile, manually, with owner approval |

---

## 15. Infrastructure impact

| Item | Impact |
|---|---|
| New services | None |
| New processes | 1 (`gmb-fix-worker`, about 100–150 MB RSS, as the other gmb workers) |
| Postgres | 2 tables, additive migration, small |
| Redis | One rate-limit key per location (existing helper) |
| RabbitMQ | None in v1 |
| MinIO | None (PROFILE/COVER photos reuse the existing photo bucket) |
| Google Cloud | No new API (Business Information and Place Actions are already enabled). **The OAuth consent screen must be published** |
| Config | New `GMB_FIX_*` flags, all default off |

Operational complexity is **low to moderate**. The hard parts are correctness and policy, not throughput.

---

## 16. AI provider and operating cost considerations

- Providers: OpenAI, Gemini and xAI through the central configuration. The model is chosen by admin configuration,
  not code. Docs record `gpt-4o-mini` in audit replays. Production configuration was not checked.
- Rough token estimates:
  - a description proposal is about 1.5–3k input and ~400 output tokens;
  - a service-description batch (≤ 10 services) is about 2–4k input and ~1k output;
  - a keyword-phrasing call is about 2k input and ~600 output.

  Multiply by the configured model's current price. **No pricing table exists in code**, and this report does not
  quote prices from memory.
- An audit with a remote AI provider is about one larger call (`GMB_AUDIT_AI_MAX_OUTPUT_TOKENS=4000`). Weekly
  schedules multiply that by about 4.3 per month per location. This is already disclosed in the schedule UI.
- **Cost controls:**
  - proposals only on explicit owner request (no speculative pre-generation);
  - regenerate rate limit;
  - template fallback;
  - store `prompt_tokens`/`completion_tokens` per fix (the reply and post pattern), and add the same two columns to
    `gmb_audits` (small enhancement) so cost is measurable before any automation is considered.
- Plan gating (which plans get auto-fix) is an **open product decision (D6)**. The entitlement and usage
  infrastructure exists in shared-lib/usage-service if needed.

---

## 17. Frontend implementation requirements

### Web (`sendlo-frontend`)

- `action-center.tsx`: fix badge and CTA per mode; the comment "Nothing here changes the Google profile" must change.
- New `FixPanel`: current vs proposed diff, editor with live validation (length, links, phone), regenerate, consent
  checkbox, approve, progress stepper, failure copy, retry.
- OWNER_INPUT forms: hours (regular, special, more), attributes (driven by Google's available attributes), phone,
  website, service area, action links.
- GUIDED_EXISTING deep links to replies, posts and series. **A photo upload UI is needed on web** (mobile has it).
- New hooks and types in `src/api/gmb.ts`, `src/types/gmb.ts`, `queryKeys.ts`; MSW handlers; tests in the style of the
  existing `gmb-audit*.test.tsx`.

### Mobile (`sendlo-mobile`)

- New: audit summary, Action Center list/detail and status changes (phase 1), then FixPanel (phase 2).
- Reuse the existing photo upload for photo actions.

### Both

- Copy must distinguish **"Sent to Google"**, **"Waiting for Google review"**, **"Live on Google"** and
  **"Verified by audit"**.
- Never say "ranking" or "SEO score".

---

## 18. Implementation phases (proposed; each verified before the next)

| Phase | Scope | Type | Google writes added | Priority |
|---|---|---|---|---|
| **P0 — Prerequisites** | (a) Owner publishes the OAuth consent screen; (b) merge and deploy `6d4cbfa`; (c) decisions D1–D6 (§19); (d) confirm production flags (`GMB_AUDIT_AI_PROVIDER`, `GMB_AUDIT_PERFORMANCE_ENABLED`, `GMB_LOCATION_PHOTOS_ENABLED`) read-only | Ops / decisions | none | **Blocking** |
| **P1 — Connect what exists** | Static fix-mode map; additive `fix` field on action responses; deep links (replies, posts, series, photos, owner services, business context); correct `GOOGLE_MEDIA_WRITE` labelling for gallery photo checks; MANUAL_OUTSIDE instructions with a GBP link; web UI; if D3 requires it, remove the REVIEW_COLLECTOR mapping | Small enhancement + web | none | High |
| **P2 — Fix engine + description** | Tables, worker, endpoints, consent, STALE/UNKNOWN/pending handling, read-back, re-audit; **one** kind: `DESCRIPTION` via `locations.patch`; AI proposal + validator; web FixPanel | New backend + web | `profile.description` | High |
| **P3 — Services** | `SERVICE_ITEMS`: add structured services from Google's catalogue that the owner confirms, plus owner services; AI service descriptions; read-modify-write | New backend + web | `serviceItems` | Medium |
| **P4 — Owner facts** | Hours, special hours, more hours, attributes, phone, website, service area, Place Action links; form-driven, no AI values | New backend + web | those fields | Medium |
| **P5 — Photos + batch** | PROFILE/COVER upload; batch approve; token columns on audits; admin stats | Small enhancement + new | media PROFILE/COVER | Medium |
| **P6 — Keyword suggestions** | §9 with provenance; feeds description and service proposals | New backend + web | none | Lower (needs the Performance flag) |
| **P7 — Mobile** | Audit summary, Action Center, then FixPanel | New mobile | none | After P2–P4 |
| **P8 — Limited automatic execution** | Only after measured P2–P4 data (rejection, edit and failure rates). Candidate: adding a structured service that is both in Google's category catalogue and already in the owner's Sendlo services, under an explicit per-kind consent | New | — | Deferred, needs a fresh approval |

**Not planned:**

- writes to name, primary category, address or open status;
- automatic acceptance or revert of Google updates;
- Q&A;
- search volume or ranking;
- competitor comparison (Places off, ToS and cost);
- website crawling;
- AI-generated business photos;
- image-quality vision analysis.

---

## 19. Dependencies, blockers and decisions needed

| # | Item | Owner | Blocks |
|---|---|---|---|
| B1 | OAuth consent screen in Testing → refresh tokens die after 7 days. Publish the app in Google Cloud Console (project 531584733741) | Owner | P2+ (any background write or verification) |
| B2 | `6d4cbfa` (grant retirement) unmerged and undeployed (re-verified 2026-11-23, §0) | Owner approval | P2+ |
| B3 | ~~Production flags unknown~~ Resolved 2026-11-23: photos, remote AI, Performance and schedules are all on (§0) | — | — |
| D1 | **Freeze exception:** approve this feature's scope as an exception to the 2026-08-01 backend freeze | Owner | All |
| D2 | Approval model: confirm per-change approval for every profile write in v1 (recommended) | Owner | P2 |
| D3 | **Review Collector gating** (`collector_service.py:133`, ≥ 4 stars → Google link only): keep, change (offer the Google link to every rating), or stop recommending it from the Action Center. Also review AI-drafted customer review text against "content that does not represent a genuine experience" | Owner + legal | P1 mapping; independent compliance risk |
| D4 | Retention of `approved_value` after publish, and of fix history beyond 30 days (ties into the pending audit result-retention decision) | Legal / product | P2 schema defaults |
| D5 | Which fix kinds are in scope at all (recommend the P2–P4 list; name, primary category and address excluded) | Owner | P2–P4 |
| D6 | Plan gating and AI cost budget per account | Owner | P2 launch |
| Ext | Google may hold or reject edits; Sendlo cannot speed up review | Google | UX expectations |

---

## 20. Risks and recommendations

| Risk | Severity | Mitigation |
|---|---|---|
| A policy breach disables Sendlo's whole Google API project (all customers) | **Critical** | Per-change consent; no name/category/address writes; no auto-revert; validator bans stuffing; conservative P8 |
| Refresh-token expiry makes fixes fail silently | **High** | B1/B2 before P2; FAILED `google_auth_failed` with a reconnect CTA |
| AI invents facts (services, awards, years) | **High** | Fact-grounding validator; facts only from owner or Google; owner approval; deterministic confidence |
| Overwriting the owner's own Google edits | **High** | `before_hash` precondition just before write → STALE; never a blind write |
| `serviceItems` whole-list replace drops items | **High** | Read-modify-write from a fresh read; unit-tested diff; precondition |
| Users read "accepted" as "live" | Medium | Three-level verification copy; `hasPendingEdits` |
| Review gating drives policy exposure through Action Center recommendations | **High** (pre-existing) | D3 |
| Snapshot retention vs rollback expectations | Medium | 30-day window stated in UI; rollback only through a new approved fix |
| Ambiguous writes (timeouts) | Medium | UNKNOWN reconciliation; PATCH idempotency; photos keep their no-blind-retry rule |
| AI cost growth with schedules and fixes | Low–Medium | Explicit triggers only; token columns; template fallback; flags off |
| Scope creep (website, competitors, volume, vision) | Medium | Explicitly out of v1 (§18) |
| Documentation drift across the three GMB docs | Medium | Update `GMB_AUDIT_ARCHITECTURE.md`, `GMB_FRONTEND_INTEGRATION.md`, `frontend-integration/14-gmb.md` and `00-current-state.md` in the same change as each phase |

**Bottom line:** Sendlo is unusually well placed for this feature: the audit, the action tracking and three safe
write paths exist. The remaining work is a narrow, safety-heavy write layer. Approve P0 and P1 first. P1 delivers
visible "fix it in Sendlo" value with **zero new Google writes**, while the blockers are cleared.

---

## Appendix A — Google sources (read 2026-11-23)

- Business Information API `locations.patch`: https://developers.google.com/my-business/reference/businessinformation/rest/v1/locations/patch
- `locations.updateAttributes`: https://developers.google.com/my-business/reference/businessinformation/rest/v1/locations/updateAttributes
- Location resource and field limits: https://developers.google.com/my-business/reference/businessinformation/rest/v1/locations and `.../v1/accounts.locations`
- Quota limits (10 edits/min per profile): https://developers.google.com/my-business/content/limits
- Place Action links: https://developers.google.com/my-business/reference/placeactions/rest/v1/locations.placeActionLinks
- Media categories (LOGO → PROFILE alias, COVER): https://developers.google.com/my-business/reference/rest/v4/accounts.locations.media
- Business Profile APIs policies (consent, no auto-revert, 30-day storage): https://developers.google.com/my-business/content/policies
- Guidelines for representing your business: https://support.google.com/business/answer/3038177
- Edit your Business Profile (750 chars, review before live, name change may need re-verification): https://support.google.com/business/answer/3039617
- Business Profile edit/content rules (rejections, suspension): https://support.google.com/business/answer/13762416
- Maps prohibited & restricted content (fake engagement, review gating): https://support.google.com/contributionpolicy/answer/7400114

Not confirmed from Google pages: the HTTP verbs and scope of the Place Action Links methods (assumed
`business.manage`, as all GBP APIs). Confirm during P4.

## Appendix B — Code evidence index

- Audit engine and catalogue: `gmb-service/app/services/audit/{registry,engine,scoring,collector,ai,snapshot}.py`, `checks/*.py`
- Sendlo action map: `gmb-service/app/services/audit/registry.py:85-104`
- Action Center: `gmb-service/app/models/gmb_audit_action.py`, `repositories/gmb_audit_action_repository.py:53-60`, `api/v1/audit_center.py`, migration `a9d4e2f7c1b3`
- Google client reads and writes: `gmb-service/app/services/google_client.py` (writes at 1202, 1238, 1285, 1309, 1479–1530; audit reads 1353–1650)
- OAuth scope: `gmb-service/app/core/config.py:69`; auth URL `google_client.py:714`
- Photos (excludes PROFILE/COVER): `gmb-service/app/services/location_photo_service.py`, `models/enums.py:747`
- Content retention policy: `gmb-service/app/models/gmb_location.py` (module docstring)
- Review gating: `review-service/app/services/collector_service.py:133,149`; `review-service/app/models/enums.py:138`
- AI library: `ai-lib/README.md`, `ai-lib/sendlo_ai/providers/base.py:21` (token counts best-effort)
- Admin GMB client: `admin-service/app/clients/gmb_service_client.py:18`
- Web Action Center: `sendlo-frontend/src/components/gmb/action-center.tsx`
- Mobile GMB screens: `sendlo-mobile/src/app/gmb/*` (no audit screens)
