# GMB Deep Audit — Architecture (GMB-AUDIT-1, extended by GMB-AUDIT-2)

The Google Business Profile Deep Audit is a read-only health report for one
connected location. It works for new and established businesses, for
businesses that use Sendlo and ones that do not, and for marketers auditing a
client whose profile their Google login can manage. Nobody types in business
data: everything comes from Google (or, optionally, from Sendlo settings that
already exist).

**AUDIT-1 does not provide:**

- Google Maps or Search rank, or any ranking score
- competitor comparison or competitor ranking (no Places API)
- Q&A (Google discontinued the Q&A API on 2025-11-03)
- a PDF or HTML report (the API returns structured data; rendering is GMB-AUDIT-4)
- website, social, SEO, AEO or GEO audits
- retired Google metrics (search counts, photo views)

## 1. Pipeline

```
POST /gmb/audits ──► gmb_audits row (QUEUED)
                          │  gmb-audit-worker claims it (conditional UPDATE + claim token)
                          ▼
   COLLECTING   fresh, READ-ONLY Google collection; each source fails on its own
                          ▼
   ANALYZING    deterministic engine (120 checks) → findings → scores + risk gate
                          ▼
   AI_ANALYZING AI enrichment → validator → (rejected? one more provider → template)
                          ▼
   COMPLETED | PARTIAL          FAILED only when no usable result exists
```

Two layers, strictly separated:

| Layer | Role | Can it change facts or scores? |
|---|---|---|
| Deterministic engine (`app/services/audit/engine.py`, `scoring.py`) | Source of truth: outcomes, severities, evidence, scores | — |
| AI layer (`app/services/audit/ai.py`) | Explains, prioritises, plans; review themes; keyword interpretation | **No.** It runs after findings and scores are fixed; its output is validated and replaced by a deterministic template when invalid |

The worker commits after every stage, so a polling client sees real progress.

## 2. Data collection (`app/services/audit/collector.py`)

Audit-specific; it never reuses the stored sync rows. That way an audit works
for a location Sendlo has never synced, and stays fresh. Nothing collected is
written to the sync tables.

| Source | Google call (read-only) | Notes |
|---|---|---|
| PROFILE | Business Information v1 `locations.get` with the audit `readMask` (adds description, service area, special/more hours, opening date, full metadata, labels, language) | The enable/refresh profile sync keeps its own narrower mask (boundary-tested) |
| CATEGORIES | `categories:batchGet` (`view=FULL`) | Google's own service types and more-hours types for the profile's categories. These are the **only** source of "missing service" candidates |
| GOOGLE_UPDATED | `locations.getGoogleUpdated` | `diffMask` = fields Google changed (owner review needed). Output-only `metadata`/`name` entries (Google lists `metadata` live) are dropped — the owner cannot review them |
| ATTRIBUTES | `locations.getAttributes` + `attributes.list?parent=` | Set vs available attributes |
| REVIEWS | v4 `reviews.list`, ≤ `GMB_AUDIT_REVIEW_MAX_PAGES` × 50 | Total count and average rating come from Google's summary fields; page cap → `TRUNCATED` (confidence 0.8) |
| LOCAL_POSTS | v4 `localPosts.list` (new `list_local_posts_for_audit`) | Every post on the profile, Sendlo-made or not |
| MEDIA | v4 `media.list` + `media.customers.list` (count only) | Photo categories are Google's own upload labels; never inferred from images |
| PERFORMANCE | Performance API `fetchMultiDailyMetricsTimeSeries` (one call, 8 metrics, 400 days ending 3 days ago) + `searchkeywords.impressions.monthly` (two equal ranges: the last 3 complete months and the 3 before, ≤ `GMB_AUDIT_KEYWORD_MAX_PAGES` × 100 terms each) | **Only when `GMB_AUDIT_PERFORMANCE_ENABLED=true`**. Off or 403 → `UNAVAILABLE`. Live-verified 2026-10-10: a zero day has no `value` (counted as 0); a day not returned is missing; keyword counts below a threshold come as `threshold`; terms come sorted with every exact count first, so the page cap only drops thresholded tail terms. A failed earlier keyword range only removes the comparison |
| VERIFICATION (AUDIT-2) | Verifications API `locations.getVoiceOfMerchantState` + `locations.verifications.list` | Read-only GETs (the API's `verify`/`complete` are never called). Absent booleans are false. A failed history call keeps the state. 403 → `UNAVAILABLE` (`api_not_enabled` when Google says the service is disabled) |
| ACTION_LINKS (AUDIT-2) | Place Actions API `locations.placeActionLinks.list` + `placeActionTypeMetadata.list?filter=location=…` | Read-only (create/patch/delete never called). The metadata call gives the action types Google supports for THIS location; without it, missing links are never judged. Links are never opened, only checked for a valid HTTPS form |
| SENDLO_CONFIG | Sendlo DB only | Business context, owner services, logo, granted scope, sync health. Optional enrichment |

**Source states:** `OK`, `TRUNCATED` (usable, incomplete), `FAILED`,
`UNAVAILABLE` (not enabled/authorized), `SKIPPED` (prerequisite failed).
Errors are recorded as value-free reasons (`permission_denied`,
`rate_limited`, `not_found`, `auth_expired`, …). A 401 triggers exactly one
forced token refresh for the whole run.

**OAuth:** no change. `business.manage` covers every call above.

**An audit needs profile Content.** `FAILED (no_google_data)` is decided by the
profile sources only (PROFILE … MEDIA); Performance, Verification and Action
Links are optional enrichment and never rescue an audit with no profile data.

### Performance semantics (GMB-AUDIT-2)

- Trends (PER_001–006: impressions, year-over-year, calls, directions, website
  clicks, actions per 100 impressions) are **OBSERVED**, never scored: each
  reports the exact periods, the change and `direction` (±5% = flat). A decline
  is an observation, never a profile defect or a cause. No earlier period →
  `UNKNOWN`, never an invented comparison.
- Scored (Performance domain, weight 15 unchanged): a channel the profile
  offers produces any action — website clicks (PER_007), calls (PER_011),
  direction requests for a storefront (PER_012) — judged only with ≥ 50
  impressions in 90 days (else `UNKNOWN`), heuristic confidence 0.7.
- PER_013 reports the history Google returned; PER_014 reports Reserve with
  Google bookings.
- Search terms are **Local Relevance** (KWD_001–004 + REL_007): what people
  search for vs what the profile says. Counts are monthly-range impressions,
  never positions; only exact counts are compared across periods; brand vs
  non-brand needs a distinctive word in the name (else `UNKNOWN`).
- Verification (RSK_010 critical, RSK_011 high, VER_001 observed) only restates
  Google's reported state; nothing reported is never a problem. Action links
  (ACT_001–004) are judged only against Google's applicable types.

## 3. Check catalogue

Each check is a pure function registered with its full metadata (`check_id`,
domain, severity, description, rule, evidence requirements, recommendation,
sources, Sendlo action, rule version). The catalogue is versioned
(`CATALOG_VERSION`), and each audit stores the engine and catalogue versions it
ran.

**Outcomes:**

| Outcome | Meaning | Scored? |
|---|---|---|
| PASS / PARTIAL / FAIL | Rule evaluated | 1 / 0.5 / 0 |
| UNKNOWN | A required source was not usable, or the rule errored | Excluded. It lowers coverage and is **never** a zero |
| NA | Does not apply to this profile | Excluded |
| OBSERVED | A fact worth reporting that must not be scored | Excluded |

**New businesses:** a profile is *early-stage* when its opening date is within
the last 12 months. If the opening date is unknown, a profile with no reviews
at all counts as early-stage. On such a profile, "0 reviews", "no recent
reviews" and "no posts yet" are **OBSERVED** with guidance, not FAIL. A
profile known to be older keeps the FAIL ("missing despite an established
profile").

**Sendlo independence:** checks that read Sendlo configuration return NA when
that configuration is absent. A Sendlo feature being enabled never changes any
outcome; Sendlo actions are attached to findings only as a mapping.

<!-- Generated from app/services/audit/catalog.py (catalog_as_dicts) -->
Catalogue version `2026.11.1` — **135 checks** (RISK 13, PROFILE 36, CATEGORIES 5, SERVICES 10, REPUTATION 21, PHOTOS 12, POSTS 15, LOCAL_RELEVANCE 11, PERFORMANCE 12). 26 are heuristic (lower confidence); 12 are informational (reported, never scored).

| ID | Domain / area | Sev | Check | Rule | Sources | Sendlo action |
|---|---|---|---|---|---|---|
| RSK_001 | RISK / RISK | CRITICAL | Business is not marked permanently closed | openInfo.status != CLOSED_PERMANENTLY | PROFILE | — |
| RSK_002 | RISK / RISK | HIGH | Business is not marked temporarily closed | openInfo.status != CLOSED_TEMPORARILY | PROFILE | — |
| RSK_003 | RISK / RISK | CRITICAL | Profile is verified and under owner control | metadata.hasVoiceOfMerchant is true | PROFILE | — |
| RSK_004 | RISK / RISK | HIGH | No duplicate-location indicator | metadata.duplicateLocation is empty | PROFILE | — |
| RSK_005 | RISK / RISK | HIGH | No unreviewed Google updates | getGoogleUpdated diffMask is empty (falls back to metadata.hasGoogleUpdated) | PROFILE | — |
| RSK_006 | RISK / RISK | HIGH | Posting is allowed | metadata.canOperateLocalPost is not false | PROFILE | — |
| RSK_007 | RISK / RISK | HIGH | Business name is not stuffed (heuristic) | PARTIAL when the name has a separator and contains the locality/category word, or has > 8 words | PROFILE | — |
| RSK_008 | RISK / RISK | HIGH | Sendlo has full Business Profile access | stored OAuth scope includes business.manage | SENDLO_CONFIG | — |
| RSK_009 | RISK / RISK | MEDIUM | Sendlo data sync is healthy | no FAILED review or profile sync (NA if the location is not enabled in Sendlo) | SENDLO_CONFIG | — |
| RSK_010 | RISK / VERIFICATION | CRITICAL | No guideline-compliance action required by Google | VoiceOfMerchantState has no complyWithGuidelines action | VERIFICATION | — |
| RSK_011 | RISK / VERIFICATION | HIGH | No verification or ownership action required | FAIL: verify or resolveOwnershipConflict; PARTIAL: waitForVoiceOfMerchant; PASS: hasVoiceOfMerchant with no action; UNKNOWN otherwise | VERIFICATION | — |
| RSK_012 | RISK / RISK | INFO | Your edits awaiting Google review | reported only; output-only fields ignored | GOOGLE_UPDATED | — |
| VER_001 | RISK / VERIFICATION | INFO | Verification history | reported only | VERIFICATION | — |
| ACT_001 | PROFILE / ACTIONS | MEDIUM | Booking or ordering links for the actions Google supports | NA when Google lists no action types; PASS when every listed type has a link; PARTIAL when some do; FAIL when none do | ACTION_LINKS | — |
| ACT_002 | PROFILE / ACTIONS | MEDIUM | Action links are valid HTTPS links | every link has scheme https and a host | ACTION_LINKS | — |
| ACT_003 | PROFILE / ACTIONS | LOW | A preferred link is chosen | every action type with 2+ links has one marked preferred | ACTION_LINKS | — |
| ACT_004 | PROFILE / ACTIONS | INFO | Who provides the action links | reported only | ACTION_LINKS | — |
| ATT_001 | PROFILE / ATTRIBUTES | MEDIUM | Profile attributes are set | >= 1 attribute has a value | ATTRIBUTES | — |
| ATT_002 | PROFILE / ATTRIBUTES | MEDIUM | Attribute coverage | PASS >= 50%; PARTIAL 20-49%; FAIL < 20% | ATTRIBUTES | — |
| ATT_003 | PROFILE / ATTRIBUTES | LOW | Accessibility attributes answered (heuristic) | >= 1 available accessibility attribute answered | ATTRIBUTES | — |
| ATT_004 | PROFILE / ATTRIBUTES | LOW | Payment attributes answered (heuristic) | >= 1 available payment attribute answered | ATTRIBUTES | — |
| ATT_005 | PROFILE / ATTRIBUTES | LOW | Service-option attributes answered (heuristic) | >= 1 available service-option attribute answered | ATTRIBUTES | — |
| ATT_006 | PROFILE / ATTRIBUTES | MEDIUM | Link attributes are set | when URL-type attributes are available, >= 1 is set | ATTRIBUTES | — |
| ATT_007 | PROFILE / ATTRIBUTES | LOW | Link attributes are complete | every set URL attribute carries a value | ATTRIBUTES | — |
| ATT_008 | PROFILE / ATTRIBUTES | LOW | Appointment and ordering attributes answered (heuristic) | >= 1 available appointment/reservation/ordering attribute answered (NA when none are offered) | ATTRIBUTES | — |
| HRS_001 | PROFILE / HOURS | HIGH | Opening hours are set | regularHours has >= 1 period (NA when permanently closed) | PROFILE | — |
| HRS_002 | PROFILE / HOURS | MEDIUM | Opening hours are well-formed | every period valid, non-zero length, no overlaps | PROFILE | — |
| HRS_003 | PROFILE / HOURS | LOW | No implausibly short opening periods (heuristic) | no period shorter than 120 minutes | PROFILE | — |
| HRS_004 | PROFILE / HOURS | LOW | Special hours planned ahead (heuristic) | PASS when >= 1 special-hours entry falls in the next 90 days | PROFILE | — |
| HRS_005 | PROFILE / HOURS | LOW | Special hours are not stale | when special hours exist, >= 1 is today or later | PROFILE | — |
| HRS_006 | PROFILE / HOURS | LOW | Additional hours are set where supported | when the category supports more-hours types, >= 1 is set | PROFILE, CATEGORIES | — |
| HRS_007 | PROFILE / HOURS | MEDIUM | Hours are consistent with the open status | open_status CLOSED_* with regular hours -> PARTIAL | PROFILE | — |
| PRF_001 | PROFILE / PROFILE | CRITICAL | Business name is set | title is non-empty | PROFILE | — |
| PRF_002 | PROFILE / PROFILE | HIGH | Business description is present | profile.description is non-empty | PROFILE | GOOGLE_PROFILE_WRITE |
| PRF_003 | PROFILE / PROFILE | MEDIUM | Description uses enough of the space available | PASS >= 250 chars; PARTIAL 100-249; FAIL < 100 | PROFILE | GOOGLE_PROFILE_WRITE |
| PRF_004 | PROFILE / PROFILE | MEDIUM | Description contains no links or contact details | no URL, email or phone pattern in description | PROFILE | — |
| PRF_005 | PROFILE / PROFILE | LOW | Description avoids promotional wording (heuristic) | no promotional terms; < 30% capitalised letters | PROFILE | — |
| PRF_006 | PROFILE / PROFILE | HIGH | Primary phone number is set | phoneNumbers.primaryPhone is non-empty | PROFILE | — |
| PRF_007 | PROFILE / PROFILE | MEDIUM | Phone number looks valid | digit count between 7 and 15 | PROFILE | — |
| PRF_008 | PROFILE / PROFILE | HIGH | Website is set | websiteUri is non-empty | PROFILE | — |
| PRF_009 | PROFILE / PROFILE | MEDIUM | Website link uses HTTPS | websiteUri starts with https:// | PROFILE | — |
| PRF_010 | PROFILE / PROFILE | LOW | Website is the business's own site | website host is not a social/link-in-bio host | PROFILE | — |
| PRF_011 | PROFILE / PROFILE | CRITICAL | Address or service area is defined | storefront address present OR service area places present | PROFILE | — |
| PRF_012 | PROFILE / PROFILE | MEDIUM | Address is complete | PASS all of addressLines, locality, administrativeArea, postalCode; PARTIAL if one missing | PROFILE | — |
| PRF_013 | PROFILE / PROFILE | HIGH | Service-area business lists the areas it serves | service-area-only business has >= 1 place | PROFILE | — |
| PRF_014 | PROFILE / PROFILE | LOW | Service area is focused (heuristic) | PASS <= 20 places; PARTIAL above | PROFILE | — |
| PRF_015 | PROFILE / PROFILE | LOW | Opening date is set | openInfo.openingDate present | PROFILE | — |
| PRF_016 | PROFILE / PROFILE | LOW | Profile language matches your Sendlo settings | profile languageCode prefix == Sendlo context language prefix | PROFILE, SENDLO_CONFIG | BUSINESS_CONTEXT |
| PRF_017 | PROFILE / PROFILE | LOW | Business name matches your Sendlo settings (heuristic) | normalized names equal, or one contains the other | PROFILE, SENDLO_CONFIG | BUSINESS_CONTEXT |
| CAT_001 | CATEGORIES / CATEGORIES | CRITICAL | Primary category is set | categories.primaryCategory present | PROFILE | — |
| CAT_002 | CATEGORIES / CATEGORIES | MEDIUM | Additional categories are used | PASS >= 1 additional category | PROFILE | — |
| CAT_003 | CATEGORIES / CATEGORIES | LOW | No duplicated categories | no duplicate category ids | PROFILE | — |
| CAT_004 | CATEGORIES / CATEGORIES | MEDIUM | Category matches how you describe the business in Sendlo (heuristic) | any word of the Sendlo category appears in the Google primary/additional category names | PROFILE, SENDLO_CONFIG | BUSINESS_CONTEXT |
| CAT_005 | CATEGORIES / CATEGORIES | MEDIUM | Structured services belong to your categories | every structured serviceTypeId is in the categories' serviceTypes | PROFILE, CATEGORIES | — |
| SVC_001 | SERVICES / SERVICES | HIGH | Services are listed | >= 1 service item | PROFILE | GOOGLE_SERVICES_WRITE |
| SVC_002 | SERVICES / SERVICES | MEDIUM | Enough services are listed | PASS >= 5; PARTIAL 1-4 | PROFILE | GOOGLE_SERVICES_WRITE |
| SVC_003 | SERVICES / SERVICES | HIGH | Coverage of your category's standard services | PASS >= 50%; PARTIAL 20-49%; FAIL < 20% (by serviceTypeId or exact name) | PROFILE, CATEGORIES | GOOGLE_SERVICES_WRITE |
| SVC_004 | SERVICES / SERVICES | MEDIUM | Services have descriptions | PASS >= 80% described; PARTIAL 30-79%; FAIL < 30% | PROFILE | GOOGLE_SERVICES_WRITE |
| SVC_005 | SERVICES / SERVICES | LOW | Service descriptions are informative | described services have >= 40 characters | PROFILE | — |
| SVC_006 | SERVICES / SERVICES | LOW | No duplicate services | normalized service names are unique | PROFILE | — |
| SVC_007 | SERVICES / SERVICES | LOW | Service names are plain (heuristic) | no service name contains the locality or promotional words | PROFILE | — |
| SVC_008 | SERVICES / SERVICES | MEDIUM | Services you entered in Sendlo are on Google | each active Sendlo owner service name appears among the Google service names | PROFILE, SENDLO_CONFIG | GOOGLE_SERVICES_WRITE |
| SVC_009 | SERVICES / SERVICES | LOW | Services mentioned in the description are listed (heuristic) | no category-catalogue service name appears in the description while missing from the services | PROFILE, CATEGORIES | GOOGLE_SERVICES_WRITE |
| SVC_010 | SERVICES / SERVICES | LOW | Prices are shown on services | >= 1 service has a price | PROFILE | — |
| REV_001 | REPUTATION / REVIEWS | HIGH | Review volume | PASS >= 10; PARTIAL 1-9; 0 -> OBSERVED on an early-stage profile, otherwise FAIL | REVIEWS | — |
| REV_002 | REPUTATION / REVIEWS | HIGH | Average rating | PASS >= 4.3; PARTIAL 3.8-4.29; FAIL < 3.8 | REVIEWS | — |
| REV_003 | REPUTATION / REVIEWS | MEDIUM | Recent reviews | PASS newest <= 90 days; PARTIAL <= 180; FAIL older | REVIEWS | — |
| REV_004 | REPUTATION / REVIEWS | MEDIUM | Review momentum | PASS last >= previous and > 0; PARTIAL fewer but > 0; FAIL 0 (OBSERVED on an early-stage profile) | REVIEWS | — |
| REV_005 | REPUTATION / REVIEWS | MEDIUM | Reviews in the last 30 days | PASS >= 1 review created in the last 30 days | REVIEWS | — |
| REV_006 | REPUTATION / REVIEWS | HIGH | Review response rate | PASS >= 80%; PARTIAL 40-79%; FAIL < 40% | REVIEWS | REVIEW_REPLIES |
| REV_007 | REPUTATION / REVIEWS | HIGH | Recent review response rate | PASS >= 80%; PARTIAL 40-79%; FAIL < 40% | REVIEWS | REVIEW_REPLIES |
| REV_008 | REPUTATION / REVIEWS | HIGH | Negative reviews are answered | PASS when no 1-2 star review is unanswered | REVIEWS | REVIEW_REPLIES |
| REV_009 | REPUTATION / REVIEWS | HIGH | No old unanswered negative reviews | PASS when none older than 7 days is unanswered | REVIEWS | REVIEW_REPLIES |
| REV_010 | REPUTATION / REVIEWS | MEDIUM | Recent positive reviews are answered | PASS 0; PARTIAL 1-3; FAIL > 3 | REVIEWS | REVIEW_AUTOMATION |
| REV_011 | REPUTATION / REVIEWS | MEDIUM | Reply speed (heuristic) | PASS median <= 2 days; PARTIAL <= 7; FAIL > 7 | REVIEWS | REVIEW_REPLIES |
| REV_012 | REPUTATION / REVIEWS | HIGH | Replies accepted by Google | PASS when no reply is REJECTED or has a policy violation | REVIEWS | REVIEW_REPLIES |
| REV_013 | REPUTATION / REVIEWS | LOW | Replies not stuck in moderation | PASS when no reply is PENDING | REVIEWS | — |
| REV_014 | REPUTATION / REVIEWS | MEDIUM | Share of recent negative reviews | PASS <= 10%; PARTIAL 11-20%; FAIL > 20% (needs >= 5 recent reviews) | REVIEWS | — |
| REV_015 | REPUTATION / REVIEWS | MEDIUM | Recent rating trend | PASS drop <= 0.1; PARTIAL drop <= 0.3; FAIL larger drop (needs >= 5 recent reviews) | REVIEWS | — |
| REV_016 | REPUTATION / REVIEWS | INFO | Rating distribution | reported only | REVIEWS | — |
| REV_017 | REPUTATION / REVIEWS | LOW | Replies are substantive | PASS <= 20% of replies short; PARTIAL above | REVIEWS | REVIEW_REPLIES |
| REV_018 | REPUTATION / REVIEWS | LOW | Replies are not copy-pasted | FAIL when one identical reply is used >= 3 times and on > 30% of replies; PARTIAL when used >= 3 times | REVIEWS | REVIEW_REPLIES |
| REV_019 | REPUTATION / REVIEWS | LOW | Replies contain no contact details | no reply contains a URL, email or phone pattern | REVIEWS | — |
| REV_020 | REPUTATION / REVIEWS | LOW | Edited reviews got a fresh look | PASS when no review was updated > 1 day after its reply | REVIEWS | REVIEW_REPLIES |
| REV_021 | REPUTATION / REVIEWS | INFO | Review text available for theme analysis | reported only; >= 3 reviews with text | REVIEWS | — |
| PHO_001 | PHOTOS / PHOTOS | HIGH | Owner photos are present | >= 1 owner media item | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_002 | PHOTOS / PHOTOS | MEDIUM | Enough owner photos | PASS >= 10; PARTIAL 1-9 | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_003 | PHOTOS / PHOTOS | HIGH | Logo is set | >= 1 media item in category LOGO | MEDIA | — |
| PHO_004 | PHOTOS / PHOTOS | HIGH | Cover photo is set | >= 1 media item in category COVER | MEDIA | — |
| PHO_005 | PHOTOS / PHOTOS | MEDIUM | Exterior photos | storefront businesses: >= 1 EXTERIOR photo | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_006 | PHOTOS / PHOTOS | LOW | Interior photos | storefront businesses: >= 1 INTERIOR photo | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_007 | PHOTOS / PHOTOS | LOW | Work, team or product photos | >= 1 photo in AT_WORK, TEAMS, PRODUCT, FOOD_AND_DRINK or MENU | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_008 | PHOTOS / PHOTOS | MEDIUM | Photos are fresh | PASS <= 90 days; PARTIAL <= 180; FAIL older | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_009 | PHOTOS / PHOTOS | LOW | Recent photo activity | PASS >= 3; PARTIAL 1-2; FAIL 0 | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_010 | PHOTOS / PHOTOS | LOW | Photo resolution | PASS when <= 20% of photos with known size have a side < 720px | MEDIA | — |
| PHO_011 | PHOTOS / PHOTOS | LOW | Owner photos keep up with customer photos | PASS customer <= owner; PARTIAL <= 2x owner; FAIL above | MEDIA | GOOGLE_MEDIA_WRITE |
| PHO_012 | PHOTOS / PHOTOS | MEDIUM | Logo you uploaded to Sendlo is on Google | Sendlo logo present -> Google LOGO media present | MEDIA, SENDLO_CONFIG | — |
| PST_001 | POSTS / POSTS | HIGH | Google posts are published | >= 1 LIVE post (0 -> OBSERVED on an early-stage profile) | LOCAL_POSTS | POST_CREATION |
| PST_002 | POSTS / POSTS | HIGH | Latest post is recent | PASS <= 30 days; PARTIAL <= 60; FAIL older | LOCAL_POSTS | POST_SERIES |
| PST_003 | POSTS / POSTS | MEDIUM | Posting activity over 90 days | PASS >= 6; PARTIAL 2-5; FAIL 0-1 | LOCAL_POSTS | POST_SERIES |
| PST_004 | POSTS / POSTS | MEDIUM | Posting activity over 30 days | PASS >= 2; PARTIAL 1; FAIL 0 | LOCAL_POSTS | POST_SERIES |
| PST_005 | POSTS / POSTS | LOW | No long posting gaps | PASS <= 21 days; PARTIAL <= 45; FAIL longer (needs >= 2 posts) | LOCAL_POSTS | POST_SERIES |
| PST_006 | POSTS / POSTS | HIGH | No rejected posts | PASS when no REJECTED post was created in the last 90 days | LOCAL_POSTS | POST_CREATION |
| PST_007 | POSTS / POSTS | MEDIUM | Posts include images | PASS >= 70%; PARTIAL 30-69%; FAIL < 30% | LOCAL_POSTS | POST_IMAGES |
| PST_008 | POSTS / POSTS | MEDIUM | Posts include a call-to-action | PASS >= 50%; PARTIAL 20-49%; FAIL < 20% | LOCAL_POSTS | POST_CTA |
| PST_009 | POSTS / POSTS | LOW | Post links point to your own website | every CTA URL shares the website's domain | LOCAL_POSTS, PROFILE | POST_CTA |
| PST_010 | POSTS / POSTS | LOW | Call buttons have a phone number behind them | no CALL CTA unless a primary phone is set | LOCAL_POSTS, PROFILE | POST_CTA |
| PST_011 | POSTS / POSTS | LOW | Latest post is not an expired event | newest live post's event end date is not in the past | LOCAL_POSTS | POST_CREATION |
| PST_012 | POSTS / POSTS | MEDIUM | Posts have substance | PASS median >= 100 characters; PARTIAL 50-99; FAIL < 50 | LOCAL_POSTS | POST_CREATION |
| PST_013 | POSTS / POSTS | MEDIUM | No phone numbers in post text | no phone pattern in the last 20 posts | LOCAL_POSTS | POST_CTA |
| PST_014 | POSTS / POSTS | LOW | Posts are not repeated | no repeated normalized post text | LOCAL_POSTS | POST_SERIES |
| PST_015 | POSTS / POSTS | INFO | Post types used | reported only | LOCAL_POSTS | — |
| KWD_001 | LOCAL_RELEVANCE / SEARCH_TERMS | INFO | Search terms customers used | reported only | PERFORMANCE | — |
| KWD_002 | LOCAL_RELEVANCE / SEARCH_TERMS | LOW | Discovery searches (heuristic) | PASS >= 30% non-brand; PARTIAL below; UNKNOWN when the name has no distinctive word | PERFORMANCE, PROFILE | — |
| KWD_003 | LOCAL_RELEVANCE / SEARCH_TERMS | INFO | Search-term changes | reported only; only exact counts are compared (thresholded terms are not) | PERFORMANCE | — |
| KWD_004 | LOCAL_RELEVANCE / SEARCH_TERMS | INFO | Local searches (heuristic) | reported only | PERFORMANCE, PROFILE | — |
| REL_001 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | LOW | Description mentions what you are (heuristic) | any category display name (or its main word) appears in the description | PROFILE | — |
| REL_002 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | LOW | Description mentions where you are (heuristic) | profile locality appears in the description | PROFILE | — |
| REL_003 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | LOW | Description mentions your services (heuristic) | >= 1 service name appears in the description | PROFILE | — |
| REL_004 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | LOW | Posts talk about your services (heuristic) | PASS >= 1 of the last 90 days' posts mentions a service | PROFILE, LOCAL_POSTS | POST_SERIES |
| REL_005 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | LOW | Posts mention your area (heuristic) | PASS >= 1 of the last 90 days' posts mentions the locality | PROFILE, LOCAL_POSTS | POST_SERIES |
| REL_006 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | MEDIUM | Customers mention services you do not list (heuristic) | no category-catalogue service appears in review text while missing from the services | PROFILE, CATEGORIES, REVIEWS | GOOGLE_SERVICES_WRITE |
| REL_007 | LOCAL_RELEVANCE / LOCAL_RELEVANCE | MEDIUM | Search terms are reflected on the profile (heuristic) | PASS when every top non-brand keyword (up to 10) shares a word with the profile text; PARTIAL when some do not | PROFILE, PERFORMANCE | — |
| PER_001 | PERFORMANCE / PERFORMANCE | MEDIUM | Profile impressions trend | reported only (direction up/down/flat at +/-5%); never scored | PERFORMANCE | — |
| PER_002 | PERFORMANCE / PERFORMANCE | MEDIUM | Impressions compared with last year | reported only; UNKNOWN without a year of history | PERFORMANCE | — |
| PER_003 | PERFORMANCE / PERFORMANCE | MEDIUM | Calls trend | reported only | PERFORMANCE | — |
| PER_004 | PERFORMANCE / PERFORMANCE | MEDIUM | Direction requests trend | reported only | PERFORMANCE | — |
| PER_005 | PERFORMANCE / PERFORMANCE | MEDIUM | Website clicks trend | reported only | PERFORMANCE | — |
| PER_006 | PERFORMANCE / PERFORMANCE | MEDIUM | Customer actions per 100 impressions | reported only | PERFORMANCE | — |
| PER_007 | PERFORMANCE / PERFORMANCE | MEDIUM | Website gets clicks (heuristic) | website set and >= 50 impressions in 90 days -> > 0 website clicks | PERFORMANCE, PROFILE | — |
| PER_008 | PERFORMANCE / PERFORMANCE | INFO | Where customers see the profile | reported only | PERFORMANCE | — |
| PER_011 | PERFORMANCE / PERFORMANCE | MEDIUM | Phone number gets calls (heuristic) | phone set and >= 50 impressions in 90 days -> > 0 call clicks | PERFORMANCE, PROFILE | — |
| PER_012 | PERFORMANCE / PERFORMANCE | MEDIUM | Storefront gets direction requests (heuristic) | storefront address and >= 50 impressions in 90 days -> > 0 direction requests | PERFORMANCE, PROFILE | — |
| PER_013 | PERFORMANCE / PERFORMANCE | INFO | Performance history available | reported only | PERFORMANCE | — |
| PER_014 | PERFORMANCE / PERFORMANCE | INFO | Bookings through Google | reported only; NA when none recorded | PERFORMANCE | — |

## 4. Finding model

The result tier is stored on `gmb_audits.findings`, one object per check, in
catalogue order:

```
finding_id      "F-001"… (stable catalogue position within an audit)
check_id        "PST_002"     rule_version "1"
outcome         PASS | PARTIAL | FAIL | UNKNOWN | NA | OBSERVED
severity        CRITICAL | HIGH | MEDIUM | LOW | INFO
impact_area     domain (PROFILE, CATEGORIES, SERVICES, REPUTATION, PHOTOS, POSTS,
                LOCAL_RELEVANCE, PERFORMANCE, RISK);  area: report sub-section
title, current_state, recommendation   fixed Sendlo text (no Google values)
confidence      rule confidence × source confidence
source          ["Google Local Posts", ...]
sendlo_action   {key, type: SENDLO_AVAILABLE|SENDLO_FUTURE, feature, label} | null
created_at
```

The evidence tier is stored at `gmb_audits.evidence.findings[finding_id]` as
`{detail, values}`: the measured Google-derived values (e.g. "Last live post
was 47 days ago"). The API joins it to the finding as `evidence` while it is
retained.

Findings are written once at completion and never edited.

## 5. Scoring (`app/services/audit/scoring.py`)

| | |
|---|---|
| Severity weights | CRITICAL 8 · HIGH 5 · MEDIUM 3 · LOW 1 · INFO 0 |
| Domain score | `100 × Σ(weight × outcome) / Σ(weight of evaluated checks)` |
| Domain coverage | evaluated weight / (evaluated + UNKNOWN weight). **< 60% → `INSUFFICIENT_DATA`** (no number) |
| Domain weights | Profile Health 20 · Categories 10 · Services 10 · Reputation 20 · Photos 10 · Posts & Content 10 · Local Relevance 5 · Performance 15 |
| Overall (GMB Health Score) | Weighted mean of SCORED domains, weights re-normalised. < 50% of the weight available → `INSUFFICIENT_DATA` |
| Bands | ≥ 85 EXCELLENT · ≥ 70 GOOD · ≥ 50 NEEDS_ATTENTION · else POOR |
| Audit coverage | Share of all applicable weighted checks actually evaluated |
| Confidence | Σ(domain weight × domain coverage × rule confidence) / 100 → HIGH ≥ 0.8, MEDIUM ≥ 0.6, LOW |

Hours and attributes are part of Profile Health. Performance without data is
`INSUFFICIENT_DATA`, never 0. It also lowers overall confidence, because its
weight is unavailable.

### Risk gate

Risk is **not** a weighted domain.

| Risk outcome | Effect |
|---|---|
| A FAILED critical risk check (permanently closed, not verified) | Overall score capped at **40**, band `ACTION_REQUIRED` |
| A FAILED high risk check (temporarily closed, duplicate indicator, Google-changed fields awaiting review, posting not allowed, Business Profile access not granted) | Overall score capped at **70** |
| Name-stuffing heuristic | Only ever PARTIAL (flag for review). It never triggers the gate |

Risk wording is factual ("this profile has a significant verification risk").
It never claims Google penalised the business.

## 6. AI layer

- **Uses the existing infrastructure:** `sendlo_ai.ProviderRouter` via the
  shared Review-Service provider chain (`post_provider_config.build_router`).
  `GMB_AUDIT_AI_PROVIDER`: `template` (no AI call, dev/CI default), `none`, or
  remote (production).
- **Input:** audit metadata (primary category, locality, early-stage flag),
  scores and issue counts, findings (id, check, domain, severity, outcome,
  title, detail, values, recommendation, Sendlo action), and at most 15 recent
  review excerpts (≤ 280 chars).
  - Excerpts are taken from REV_021 with links, emails and phone numbers
    redacted.
  - The business's own name is replaced by `[business name]`.
  - Never sent: reviewer names or photos, Google resource ids, tokens,
    credentials, raw Google payloads.
- **Output:** strict JSON (`AUDIT_AI_SCHEMA`, structured-output compatible):
  `executive_summary`, `overall_interpretation`, `strengths`,
  `top_priorities` (≤ 5), `opportunities`, `domain_insights`, `review_themes`,
  `local_relevance_insights`, `keyword_insights`, `thirty_day_plan` (weeks
  1–4), `sendlo_actions`. Every statement carries `finding_ids`.

**AUDIT-2 (prompt `audit-3`):** the input lists `search_term_finding_ids`; the
prompt adds rules for trends (state the change and period, never a cause; impressions
are not positions), thresholded terms (no number), links (missing / not HTTPS only)
and verification (restate only). The validator rejects the whole answer for any claim
that a link is broken or does not work (`unverified_link_claim`) — Sendlo never opens
links. Live 2026-10-10 on AUDIT-2 data: every run accepted as AI.

**AUDIT-3 (prompt `audit-4`)** — gaps found in the live AUDIT-2 analyses of 2026-10-10:

- *Review privacy:* excerpts reach the AI with capitalised words outside the business's own vocabulary
  replaced by `[name]` (over-redaction is the safe direction). A review theme that repeats 5+ consecutive
  words of an excerpt (`quoted_review`) or contains `[name]` is dropped; the prompt requires a neutral
  summary and forbids repeating one reviewer's allegation as fact.
- *Risk first:* `finalize_analysis` (deterministic, after validation, AI and template alike) puts every
  FAILED risk finding at priority 1 and week 1 of the plan, from its catalogue text. Live, Druve's
  score-capping Google phone change had been left out of every priority.
- *Priority facts:* each priority gains `confidence` (lowest cited finding), `sendlo_can_assist`,
  `owner_action_required` (part of the fix is outside Sendlo) and `evidence` (cited details). Additive JSON.
- *Trends:* the input has `performance_trends` (metric, change, exact periods, year-over-year). A statement
  citing a trend finding that gives a cause (`because`, `due to`, `indicating`, `signaling`, …) is dropped
  (`causal_claim`).
- *Search terms:* a quoted phrase must occur in the cited findings' evidence (`unsupported_quote`); the
  prompt forbids recommending brand terms as targets and asks to disclose that brand classification is
  approximate.
- *Industry:* `business.business_type` + neutral `industry_guidance` from Google's categories (salon_beauty,
  restaurant_food, health_medical, professional_services, retail, home_services, other) — guidance for
  phrasing only; every statement still cites findings.
- *Duplicates:* a priority citing only findings an earlier priority already cites is dropped
  (`duplicate_priority`).

All new reasons are per-statement (droppable); the existing safety rules still reject the whole answer.

**AUDIT-3.1 hardening:**

- The verbatim-review check applies to every statement, not only review themes.
- A cause given for a Performance change is dropped even when the statement cites another finding (detected
  from the text: a traffic metric plus a change word plus causal wording).
- Implicit comparisons in words (`doubled`, `halved`, `twice as`) are dropped (`unsupported_comparison`).
- A search term Google hides behind a threshold may only be given that number as a bound ("fewer than 15");
  otherwise `hidden_count`.
- The forced risk cards are exactly the risk-gate findings (FAILED critical/high risk checks). A risk the AI
  ranked lower moves to priority 1, and week 1 of the plan always holds a step for it.
- Items in a section the audit has no data for (no review excerpts, no search terms) are dropped rather than
  rejecting the answer.
- If the executive summary loses every statement, or the overall interpretation fails a grounding rule, that
  section alone is replaced by the deterministic text and listed in `analysis.deterministic_sections`. The
  rest stays validated AI output. A safety failure there still rejects the whole answer.

Superseded in AUDIT-3.2 (below): lowercase names are now caught when a cue identifies them.

**AUDIT-3.2 (prompt `audit-5`) — final privacy and presentation hardening:**

*Review-excerpt screening* (`prepare_excerpts`, before the prompt is built). Conservative entity
detection, applied in order:

1. Contact details: emails before links, so `name@domain` never leaves `name@`. The REV_021 builder now
   uses the same order.
2. Social handles (`@x`) and initials (`R.K.`, and 2–3-letter capitals that are not common abbreviations).
3. Names in any case after a cue:
   - honorifics before (`mr`, `dr`, `sir`, …) or after (`sir`, `ji`, `didi`, `bhaiya`, …);
   - "thanks to / ask for / named X";
   - a staff role ("stylist X");
   - "X's work/haircut".
4. Capitalised words outside the common and business vocabulary.
5. A name found mid-sentence in one excerpt is redacted in all of them.

Excerpts with letters outside the Latin script cannot be screened and are withheld. If fewer than 3
excerpts remain, none are sent and themes are dropped. The validator accepts only the refs the AI was shown.

**Not guaranteed:** a bare lowercase name with no cue ("loved how priya did it") can still reach the
provider. Mitigations: the prompt rule, `[name]`/verbatim checks on output, reviewer names never read.
Prompts, router logs and drop logs carry no review text (tested at DEBUG level); the OpenAI SDK itself
logs request bodies at DEBUG, so `LOG_LEVEL=DEBUG` must not be used in production (it is `INFO`).

*New statement-level rules* (droppable). Each is exempt when the phrase appears verbatim in the cited
findings' own evidence, such as catalogue text or the real business name:

- `brand_targeting`: advice to target, optimise for or capture brand searches / the business name, or to
  add the name to the description, services or posts. Negated forms ("rather than brand searches") are
  allowed.
- `unverified_allegation`: serious accusations (fraud, theft, harassment, abuse, …) are never repeated.
  Milder ones (rude, dirty, overcharged, …) are allowed only attributed in the same sentence ("some
  reviews mention…").
- `unsupported_claim`: superlatives about the business, claims about all or most customers, and outcome
  promises ("will bring more customers").

The overall interpretation follows the AUDIT-3.1 rule: if it fails a droppable rule, it is replaced by
the template text. Hard safety rules (ranking, competitor, penalty, broken-link, contact detail) still
reject the whole answer.

*Metadata (additive):*

- `analysis.deterministic_sections` is absent or a list drawn only from `executive_summary` and
  `overall_interpretation`. A listed section must equal the template text exactly, or validation fails.
- A forced risk priority or plan step carries `deterministic: true`, and its text must be the finding's
  catalogue text.
- Keys outside the AI schema are stripped from model output, so the model cannot supply this metadata or
  the priority enrichment fields.
- A whole-answer fallback is still `ai_status = TEMPLATE`, with no `deterministic_sections`.
- Older records without these fields load unchanged.

**Prompt-only rules:**

- describe complaints neutrally beyond the vocabulary above;
- mention the year-over-year change;
- word exact periods;
- don't invent services in words.

**AUDIT-3.3 (prompt `audit-6`)** — fixes for two issues found in the 2026-10-11 production verification
(audit `c1defbc0`):

- *Review wording never exempts a claim.* The verbatim-evidence exemption of the AUDIT-3.2 rules now uses
  only trusted text: fixed check text and Google's profile data, such as the real business name. The
  REV_021 review excerpts are left out.
  - Before: a COMPLAINT theme titled "Unprofessional …" passed because a cited review used the word.
  - Now: it is dropped (`unverified_allegation`).
  - `unreliab*` joins the milder-allegation vocabulary.
  - The prompt asks for neutral complaint-theme titles ("Professionalism concerns").
  - The `unsupported_quote` check still uses the full evidence.
- *"Google" is not a name.* `google` and `maps` are in the common-word list, so "found them on Google" is no
  longer sent as "[name]" or spread to other excerpts. Name, initial, contact and handle screening is
  unchanged. Unfamiliar capitalised words at the start of a sentence are still over-redacted (known,
  safe direction).

**AUDIT-3.4 (prompt `audit-7`)** — fixes from the 2026-10-11 Skyra report validation (audit `452db37e`):

- *Year-on-year claims* (`unsupported_yoy`, droppable). Any sentence with year-on-year wording ("year on year",
  "YoY", "last year", "same period last year", "a year ago", …) must meet three conditions:
  - it cites a finding that holds a **computed** year-on-year comparison (`_YOY_METRICS`; today only `PER_002`,
    profile impressions, and only when OBSERVED);
  - it names that metric;
  - it names no other metric (performance, calls, clicks, directions, customers, growth, …).

  Fixed check text is exempt. A failing summary or interpretation falls back to the template text.
  Naming a year from the last-year window (e.g. "September 2025") also counts as year-on-year wording.
  When a sentence rests on the year-on-year finding alone, its direction words must match the computed
  direction (up / down / flat). A sentence that also cites a 28-day trend is checked for metric only, because
  both directions may legitimately appear in it.

  Before this, "year-on-year performance has improved" (citing the 28-day trends) and "year-on-year metrics
  indicate growth" (citing review and photo findings) were kept.

  Prompt rule 19 no longer says "mention year-over-year too": it now limits the comparison to impressions.
- *Photo categories.* The Google API only shows how photos are **tagged**. `PHO_003`/`005`/`006`/`007`/`012`
  details now say exactly that, and add the count of owner photos with no category (`uncategorised_items`).
  - Example: "0 photos tagged as Exterior; 296 owner photos have no category".
  - The logo check asks the owner to confirm the logo shown in Google Business Profile.
  - Outcomes, scores and recommendations are unchanged.
- *Verified, unchanged:*
  - Search-term values are totals for the requested month range (each month's unique viewers added
    together), checked against Google's single-month responses.
  - Service counts (1,108 = 104 standard + 1,004 custom) match Google's raw data.
  - Coverage = the share of applicable checks evaluated, weighted by importance — not how much source data was
    retrieved.

### Validator (`validate_analysis`)

Output is rejected when any of the following holds:

- **Schema:** fields missing, not an object, list sizes out of bounds, text over 600 chars.
- **Citations:** an uncited statement, an unknown finding id, or a review ref that was not supplied.
- **Miscategorised citations:**
  - strengths may cite only PASS findings;
  - priorities only FAIL or PARTIAL;
  - a domain insight only its own domain;
  - review themes only the theme finding;
  - keyword insights only search-term findings, and they must be empty without keyword data.
- **Numbers:** any number not present in the cited findings' evidence or title/recommendation, or in the scores and issue counts. Action fields also allow small cadence numbers (1–5, 7, 14, 28, 30, 60, 90…).
- **Language:** ranking claims (`rank*`, `#1`, "top of Google/Maps", first page, guarantees, "SEO score"), competitor claims, penalty/suspension claims.
- **Contact details:** links, emails, phone numbers, or a leaked `[business name]` placeholder.
- **Sendlo actions:** an action not attached to a cited finding.
- **Plan:** a malformed 30-day plan.

**Per-statement grounding (`sanitize_analysis`, prompt `audit-2`).** A statement that
fails only a grounding rule — an unsupported number, a wrong/uncited/unknown citation, an unknown
review ref or Sendlo action — is dropped and never shown; the rest of the answer is kept. The whole
answer is still rejected for any ranking/competitor/penalty/contact/placeholder language, any schema
or list-size error, an invalid overall interpretation, more than 25% invalid statements, or when
every top priority is invalid. The cleaned answer must then pass the strict `validate_analysis`.
Dropped reason codes (never text) are logged as `gmb_audit.ai_statements_dropped`. Thousands
separators are one number (`1,466`). Live replay 2026-10-10 (gpt-4o-mini, 3 audits × 3): 8/9 AI.

A rejected answer uses the router's existing rule: exactly one more provider.
If that also fails, a provider error occurs, or the configuration is
unavailable, the result falls back to `template_analysis`. The template is
deterministic, built only from catalogue text, finding details and scores,
and is tested to pass the same validator.

The audit records `ai_status` (`AI` or `TEMPLATE`), `ai_fallback_reason`,
provider and model. **AI failure never fails an audit.**

Known limit: the validator cannot detect every unsupported qualitative claim
(e.g. an invented service described in words). Mitigations: the prompt rules,
mandatory citations, number grounding, the contact/placeholder bans, and the
template fallback.

## 7. Retention boundary

Google Business Profile Content may be stored for at most 30 days (see
`GmbLocation`).

| Tier | Columns | Contains | Lifetime |
|---|---|---|---|
| **Evidence (Google Content)** | `evidence`, `ai_analysis` | Measured Google values, business name/category/locality, review excerpts, keywords, the AUDIT-2 weekly Performance series (`evidence.performance`) and search-term tables (`evidence.search_keywords`), and the AI/template narrative that quotes them | `evidence_expires_at` = earliest Google fetch of the run + `GMB_AUDIT_EVIDENCE_RETENTION_DAYS` (max 30). The sweep sets both to NULL; reads hide them as soon as they expire |
| **Result (Sendlo-generated)** | `findings`, scores, coverage, confidence, risk gate, `source_status`, versions, lifecycle | Outcomes, severities, fixed catalogue text | `result_expires_at` = completion + `GMB_AUDIT_RESULT_RETENTION_DAYS` (default **30**), then the row is deleted |

Whether Sendlo-computed outcomes and scores may be kept longer than the
Content window is a **pending legal/product decision**. Until it is made,
results expire with the evidence, and **indefinite audit history is not
supported**. Raising `GMB_AUDIT_RESULT_RETENTION_DAYS` *is* that decision.

Deleting a location cascades to its audits. Sweeps run in `gmb-audit-worker`
on every pass.

## 8. API

See `GMB_FRONTEND_INTEGRATION.md` §"GMB Deep Audit". Summary:

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/gmb/audits` | Body `{location_id}` only (extra fields → 422). **202**. While a run is active for that location it returns the same audit with `created: false`. 404 for an unknown or foreign location; 409 `ACCOUNT_DISCONNECTED` / `LOCATION_CONTENT_EXPIRED`. Rate limit 5/min per client IP (`gmb-audit-create`, shared IP-keyed limiter; corrected 2026-10-12). The location does **not** need to be enabled for automation |
| GET | `/api/v1/gmb/audits/{audit_id}` | Status, `progress_pct`, `is_terminal`, result, `business` + `analysis` + (AUDIT-2, additive) `performance` + `search_keywords` (only while evidence is retained; null for older audits), retention timestamps, disclaimer |
| GET | `/api/v1/gmb/audits/{audit_id}/findings` | `?domain=` / `?outcome=` filters; `evidence` is null once expired |
| GET | `/api/v1/gmb/audits` | (GMB-AUDIT-4) Owned history, newest first: `?location_id=&status=&page=&page_size=` (≤50). Stored values only; expired results are not listed; foreign locations yield an empty page |
| GET | `/api/v1/gmb/audits/{audit_id}/report.pdf` | (GMB-AUDIT-4) PDF of the stored audit. 404 unknown/foreign/expired; 409 `AUDIT_NOT_FINISHED` / `REPORT_NOT_AVAILABLE`; 20/min per client IP; 500 `REPORT_GENERATION_FAILED` |

Clients poll `GET /gmb/audits/{id}` until `is_terminal`.

### Audit history and PDF reports (GMB-AUDIT-4)

- **Source of truth.** History items and reports present the stored scores, band, risk gate, coverage,
  confidence, `source_status` and findings exactly as recorded. Nothing is rescored with a newer engine or
  catalogue, and no Google or AI call is made (`app/services/audit/report.py`, `pdf_report.py`).
- **Narrative re-check.** While evidence is retained, the stored narrative is re-run through the current
  `sanitize_analysis` (including the AUDIT-3.4 year-on-year rule). Failing statements are withheld and
  counted in the report; a narrative that cannot pass is omitted with a note. The stored row is not modified.
- **Retention.** The PDF is built per request (reportlab, in a thread pool) and never stored, so neither
  retention tier changes. Evidence-tier content (business name, evidence detail, narrative) appears only
  while `evidence_available`; afterwards the report says so. The history name falls back to the
  location's `display_name` only while `google_content_expires_at` is in the future.
- **Ownership.** `GmbAuditRepository.list_owned` and the report path both require `audit.user_id` and the
  owning account's `user_id` to match the caller, matching `get_owned`.
- **No migration.** Existing indexes on `user_id` and `gmb_location_id` serve the history query.
- **Fonts.** Noto Sans and Noto Sans Devanagari, bundled in `app/services/audit/fonts/` (SIL OFL 1.1; source,
  versions and checksums in its `README.md`; about 1.2 MB). Devanagari is shaped with HarfBuzz (`uharfbuzz`),
  so vowel signs, reph and conjuncts are drawn correctly. Latin text is deliberately not shaped, so it copies
  and searches exactly as written.
- **Script coverage.** Latin (including accented and Latin Extended), Greek, Cyrillic and Devanagari render
  correctly. Any other script (for example Bengali, Tamil, Gurmukhi, Gujarati, Arabic, CJK or emoji) is drawn
  as U+FFFD, and the report says how many characters were replaced. It never silently prints "?".
- **Known limits.**
  - Text extraction of shaped Devanagari is lossy. Copying or searching words with conjuncts, reph, a
    pre-base ि or contextual vowel forms can drop or reorder characters, because reportlab has no
    ToUnicode entry for those shaped glyphs. The page renders correctly, and simple words extract exactly.
  - A single word that joins Devanagari and Latin letters with no space (e.g. `स्पा-Salon`) draws its
    Devanagari part unshaped: legible, but conjuncts are not joined. reportlab shapes a whole word with one font.
  - There is no italic face.
  - PDF builds are serialised in-process: shaping mutates shared font state. A build takes about 0.01–0.4 s.
- **Times.** Every time in the PDF is UTC and labelled "UTC" (e.g. `11 Oct 2026, 11:45 UTC`).
  - Aware values are converted to UTC; naive values are treated as the stored UTC; nothing uses the
    server's local zone.
  - The download file is named by the same UTC date.
  - The app's history list shows the viewer's device time zone and says that PDF reports use UTC.

## 9. Worker, retries and duplicate protection

- **At most one running audit per location:** enforced by a partial unique
  index. A racing duplicate POST returns the winner's audit.
- **One claim per run:** the claim is a conditional UPDATE, so exactly one
  worker runs an audit. Every later stage write requires the same claim token.
- **Dead workers:** a run whose claim is older than `GMB_AUDIT_CLAIM_TTL_SECONDS`
  is re-queued and restarts from collection (every step is read-only and
  idempotent). After `GMB_AUDIT_MAX_ATTEMPTS` it is FAILED
  (`max_attempts_exceeded`).
- **FAILED reasons:** `location_unavailable`, `account_disconnected`,
  `google_auth_failed`, `no_google_data`, `internal_error`,
  `max_attempts_exceeded`, `ownership_changed` (Task 9B: requested by the location's
  previous owner; ends before any Google or AI call).

## 10. Cloud / configuration dependencies

| Setting | Default | Dependency |
|---|---|---|
| `GMB_AUDIT_PERFORMANCE_ENABLED` | false | Business Profile Performance API enabled in the Google Cloud project (enabled and live-verified for project `sendlo` 2026-10-10; set `true` in production with the AUDIT-2 release) |
| `GMB_AUDIT_VERIFICATION_ENABLED` | true | My Business Verifications API enabled (done for `sendlo` 2026-10-10) |
| `GMB_AUDIT_PLACE_ACTIONS_ENABLED` | true | My Business Place Actions API enabled (done for `sendlo` 2026-10-10) |
| `GMB_AUDIT_KEYWORD_MAX_PAGES` | 3 | Search-term pages (100 each) per period |
| `GMB_AUDIT_AI_PROVIDER` | template | Set to the remote chain in production (uses the existing provider keys) |
| `GMB_AUDIT_RESULT_RETENTION_DAYS` | 30 | Legal/product decision |

Getting VoM/verification detail and place-action links needs the Verifications
and Place Actions APIs enabled (planned for GMB-AUDIT-2).

## 11. Ranking-language restrictions

Scores describe profile health, completeness, coverage, local relevance and
the business's own observed performance. They never describe where the
business appears in Google Search or Maps. This is enforced in three places:

- the fixed catalogue text (tested);
- the AI prompt and validator;
- the disclaimer returned with every audit.

## 12. Action Center and recurring audits (GMB-AUDIT-5)

### Why new tables

- **Owner state needs its own table.** Findings are written once into `gmb_audits.findings` and never edited, and the
  whole row is deleted at `result_expires_at`. Owner state (status, completion, dismissal) and cross-audit tracking
  cannot live there, so actions get `gmb_audit_actions`.
- **Schedules need their own table.** Nothing described future runs, so schedules get `gmb_audit_schedules`.
- **Audits gain three nullable columns:**
  - `schedule_id` and `scheduled_for`: the slot identity, `UNIQUE (schedule_id, scheduled_for)`;
  - `followup_at`: marks that the post-completion follow-up has run.
- **Migration:** `a9d4e2f7c1b3` is additive only, with an exact downgrade.

### Action Center

- **Created only by the audit worker's follow-up,** once per terminal audit. It is claimed with
  `UPDATE … SET followup_at = now() WHERE followup_at IS NULL` in the same transaction as the work. No API read ever
  creates an action.
- **Matching** is on **(user, location, `check_id`)**: the catalogue's stable id. It never uses display text or
  `finding_id`, which is only a position in one run's catalogue. At most one live action exists per key
  (a partial unique index where `verification <> 'VERIFIED_FIXED'`). Inserts use `ON CONFLICT DO NOTHING` and
  updates lock the row, so concurrent follow-ups never duplicate.
- **Per finding of a COMPLETED/PARTIAL audit** (FAILED audits change nothing):
  - **FAIL / PARTIAL** (severity above INFO): raise an action, or refresh the live one. Refreshing updates the
    catalogue snapshot and latest source, counts the detection, and sets `verification = STILL_DETECTED`.
  - **PASS / NA:** the live action becomes `VERIFIED_FIXED`, which closes it. If the check fails again later, a
    **new** action is raised.
  - **UNKNOWN / OBSERVED:** no change.
  - **Ordering:** an audit older than the action's `last_checked_at` never moves it.
- **Two independent fields:**
  - `status` (OPEN → IN_PROGRESS → COMPLETED / DISMISSED, with reopen) is changed **only by the owner**.
    Every change is conditional on the version the owner saw.
  - `verification` (PENDING / STILL_DETECTED / VERIFIED_FIXED) is changed **only by audits**.
  - So "completed" means the owner says it's done; "verified fixed" means an audit confirmed it. A verified-fixed
    action is read-only. A dismissed action stays dismissed when re-detected.
- **Retention:**
  - Actions store only value-free catalogue text, the owner's status and audit references. They store no
    evidence and no AI text.
  - `expires_at` is the latest applied audit's `result_expires_at`, so an action never outlives the results it
    came from. The audit worker's retention step deletes expired actions, and reads hide them immediately.
  - Audit references are `ON DELETE SET NULL`. The UI then says the source audit is no longer available.
- **Never writes to Google.**

### Recurring audits

- **Cadence:** every 1, 2 or 4 weeks, on one weekday, at a local `HH:MM` in an explicit IANA zone.
  - Nothing more frequent than weekly is allowed. Every option re-audits inside the 30-day result window.
  - Slots use local-calendar arithmetic with the recurring-series DST rules: a spring-forward gap shifts the time
    forward; a fall-back overlap takes the first instant.
  - The server's own zone is never used.
- **Trigger** (a worker step, gated by `GMB_AUDIT_SCHEDULES_ENABLED`, default **off**):
  - It locks a due row with `FOR UPDATE SKIP LOCKED`, re-checking that it is ACTIVE and due inside the lock.
  - It then checks the same eligibility as a manual audit and queues an ordinary audit tagged with the slot. In the
    same transaction it advances `next_run_at` past now.
  - Missed slots, for example while the worker was down, are not replayed: one run covers the overdue slot.
  - If a manual audit is already running, the slot is SKIPPED.
  - If the schedule is ineligible, it **pauses** with a reason (`ACCOUNT_DISCONNECTED`, `LOCATION_CONTENT_EXPIRED`,
    `LOCATION_UNAVAILABLE`) and queues no audit, so there is never a retry loop.
- **Outcome**, in the follow-up step:
  - Only the schedule's current run updates it.
  - Success resets `consecutive_failures`.
  - FAILED increments it. `account_disconnected`, `google_auth_failed` and `location_unavailable` pause at once.
    Otherwise `GMB_AUDIT_SCHEDULE_BREAKER_THRESHOLD` failures in a row (default 3) pause with
    `CONSECUTIVE_FAILURES`.
  - Retries inside one run are the audit worker's own bounded retries (`GMB_AUDIT_MAX_ATTEMPTS`).
- **Pause and cancel:**
  - Both are conditional updates. In the same transaction they **delete a scheduled run that is still QUEUED**,
    which holds no data. Row locks make this exclusive with the worker's QUEUED → COLLECTING claim.
  - A run the worker already claimed finishes normally.
  - A pause issued while the worker holds the schedule row waits for the worker to commit, then withdraws the run
    it just queued. This is tested.
  - Cancel is terminal; a new schedule can then be created.
- **Limits:**
  - One non-cancelled schedule per location (partial unique index).
  - `GMB_AUDIT_SCHEDULE_MAX_PER_USER` (default 10).
  - Rate limits: create 10/min, update 20/min, state changes 10/min, action status 60/min.
- **Cost transparency:** responses carry `usage.estimated_runs_per_month` (4.3 / 2.1 / 1.1) and `usage.uses_ai`
  (whether `GMB_AUDIT_AI_PROVIDER` is a remote provider). The UI shows both before the owner enables a schedule.
- **Logs:** `gmb_audit_schedule.*` and `gmb_audit.followup` carry Sendlo UUIDs, codes and counts only. They contain no
  Google resource names, no tokens and no review text. This is tested.
- **Inactivity:** an audit needs the location's Google Content to be within its 30-day window (`google_location_resource`
  set). What happens depends on the location:
  - **Enabled for automation, account connected:** `review_sync_worker` refreshes discovery and the profile every
    `GMB_PROFILE_REFRESH_INTERVAL_DAYS` (7). The content never expires, so the schedule keeps running even if the
    owner never signs in.
  - **Not enabled** (audits don't require it), or a refresh keeps failing: the content expires 30 days after the
    last discovery/profile fetch. At the first due slot after that, the trigger finds no usable content, queues
    nothing, and pauses with `LOCATION_CONTENT_EXPIRED`. A run queued just before expiry fails `location_unavailable`
    and pauses with the same reason.
  - **Account disconnected / Google auth failed:** pauses `ACCOUNT_DISCONNECTED`.
  - **Recovering:** the owner reconnects Google if needed, re-opens Locations (which re-runs discovery), then presses
    Resume. Resume re-checks eligibility and schedules the next slot from now; it never runs a backlog.
  - Expired content is never used, and nothing here extends the 30-day window.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/v1/gmb/actions?location_id=&view=open\|completed\|dismissed\|fixed\|all&page=&page_size=` | Owner's actions, severity first. 422 `INVALID_VIEW` |
| GET | `/api/v1/gmb/actions/summary?location_id=` | `{open, completed, dismissed, fixed}` |
| GET / PATCH | `/api/v1/gmb/actions/{id}` | PATCH `{status, dismiss_reason?, expected_version?}`. 409 `INVALID_STATUS_TRANSITION` / `VERSION_CONFLICT` / `ACTION_VERIFIED_FIXED`; 422 bad status/reason |
| GET | `/api/v1/gmb/audit-schedules/options` | Cadences, usage estimate, whether schedules are enabled |
| GET / POST | `/api/v1/gmb/locations/{id}/audit-schedule` | GET returns `data: null` when none. POST `{interval_weeks, weekday, local_time, time_zone}` returns **201**. 409 `SCHEDULES_DISABLED` / `SCHEDULE_EXISTS` / `SCHEDULE_LIMIT_REACHED` / `ACCOUNT_DISCONNECTED` / `LOCATION_CONTENT_EXPIRED` |
| GET / PUT / DELETE | `/api/v1/gmb/audit-schedules/{id}` | PUT recomputes `next_run_at` (409 `VERSION_CONFLICT` / `SCHEDULE_CANCELLED`); DELETE cancels |
| POST | `/api/v1/gmb/audit-schedules/{id}/pause` \| `/resume` | Idempotent. Resume re-checks eligibility and the feature flag |

Audit responses and history items gain an additive `triggered_by: "OWNER" | "SCHEDULE"`.

### Fix guidance (GMB-AUTOFIX-P1)

The owner approved the AI Audit & Auto-Fix scope on 2026-11-23 (`audits/AI_GMB_AUDIT_AUTOFIX_READINESS.md` §0).
P1 adds **no Google write and no AI call**. It tells the owner where each issue can be fixed today.

- **Static table** `app/services/audit/fix_modes.py`: exactly one entry per catalogue check, validated at import and
  tested against the whole catalogue.
  - `GUIDED_EXISTING`: an existing Sendlo workflow fixes it. The workflows are `REVIEW_REPLIES`,
    `REVIEW_AUTOMATION`, `POSTS`, `POST_SERIES`, `LOCATION_PHOTOS`, `OWNER_SERVICES`, `BUSINESS_CONTEXT` and
    `GOOGLE_RECONNECT`.
  - `MANUAL_OUTSIDE`: the owner changes it in Google Business Profile, using fixed Sendlo steps plus Google's own
    URL. Business name, primary category, address, open/closed status, verification and Google-made edits are
    always here (owner decision D5).
  - `NONE`: informational only (INFO checks and the observed Performance trends).
- **`fix` on every Action Center item** (additive):
  `{mode, workflow: {key, label, available} | null, manual: {key, url, steps[]} | null}`.
  - `available` follows the workflow's feature flag. Only `LOCATION_PHOTOS` is flag-gated
    (`GMB_LOCATION_PHOTOS_ENABLED`).
  - When the flag is off, `mode` falls back to `MANUAL_OUTSIDE`, and the manual steps are always present for that
    case.
  - Nothing "planned" is ever listed. P2–P4 modes are added only when those phases ship.
- **`sendlo_action` on an Action Center item is now the catalogue's current mapping for its `check_id`**, not the
  snapshot written by the audit that last saw it. A corrected or suspended mapping therefore shows at once.
- **Review Collector suspended** (owner decision D3). `SUSPENDED_SENDLO_ACTIONS = {REVIEW_COLLECTOR}`:
  - REV_001/003/004/005 no longer point at it;
  - `check()` refuses to attach it;
  - stored audit findings and narratives are shown without it (`findings`, `analysis.sendlo_actions`, the PDF);
  - the stored rows are never modified, and older audits expire within the 30-day result window.

  Review-request guidance tells the owner to ask each customer, never only the ones expected to be happy, and
  never to offer incentives or ask for particular wording or ratings. REV_001 and REV_002's fixed text no longer
  says "satisfied/happy customers", and neither does the display copy.
- **Photo labels:** `GOOGLE_MEDIA_WRITE` is `SENDLO_AVAILABLE` ("Upload photos to Google with Sendlo"), because
  GMB-PHOTOS-1 exists. It stays attached to the 8 gallery checks and is removed from PHO_003/004/012 (logo/cover):
  Sendlo cannot set those.
- **Catalogue `2026.11.1`:** mapping and wording only. No rule, outcome, severity, score or `rule_version` changed.
- **No migration.** Tests: `tests/test_gmb_autofix_p1.py`.

## 13. Google Places API (New) client (GMB-AUDIT-6.1, foundation only)

`app/services/places_client.py` + `app/services/places_budget.py`. Nothing calls them yet: there are no routes,
no tables, no worker and no UI (those are later GMB-AUDIT-6 phases). It is separate from
`GoogleBusinessProfileClient`, which uses the owner's OAuth token; this client uses Sendlo's own server API key
for public place data.

- **Endpoints:** `POST /places:searchText` (location bias), `POST /places:searchNearby` (location restriction,
  max 20, no paging), `GET /places/{id}`.
- **Authentication:** only the `X-Goog-Api-Key` header, never a `key=` query parameter.
- **Field masks:** fixed in code (`SEARCH_FIELD_MASK`, `DETAILS_FIELD_MASK`). Callers can't choose fields, and the
  mask also fixes the billing tier, so review cost before changing one.
- **Order of checks:** `GMB_PLACES_ENABLED` (default **false**; a key alone enables nothing) → key configured →
  input validation → one unit of the daily budget → a single HTTP attempt.
  - The attempt has a whole-request timeout plus a 3 s connect cap, never follows redirects, and caps the
    response at 2 MiB.
  - There are **no automatic retries**. Errors are `PlacesError.code`, and `retryable` is true only for rate
    limit, 5xx, timeout and network errors.
- **Budget:** `GMB_PLACES_DAILY_REQUEST_BUDGET` requests per UTC day for the whole service.
  - Enforced by one atomic Redis Lua check-and-increment per request (key `gmb:places:budget:YYYY-MM-DD`,
    2-day TTL), so concurrent requests can't exceed it.
  - Exhausted → `PLACES_BUDGET_EXHAUSTED` (refused, never queued). Redis down → `PLACES_BUDGET_UNAVAILABLE`
    (fail closed).
  - Attempts are counted and never refunded.
- **Privacy:**
  - Log lines carry only the operation, outcome code, HTTP status, duration and result count.
  - Exceptions carry a code only (Google's error text is dropped, with no exception chaining).
  - Place objects exclude id, name and address from their repr.
  - `log_privacy` also redacts `places/{id}`, Google API keys (`AIza…`) and `X-Goog-Api-Key` values.
- **Parsing:** optional fields Google omits stay `None` and are never defaulted. Out-of-range ratings or counts and
  non-http(s) URLs are dropped.
- **Config:** `GOOGLE_PLACES_API_KEY` (a `SecretStr`; set only in the untracked `.env`, never `NEXT_PUBLIC_*`),
  `GMB_PLACES_ENABLED`, `GMB_PLACES_BASE_URL` (must be https, no query or credentials),
  `GMB_PLACES_TIMEOUT_SECONDS` (10), `GMB_PLACES_DAILY_REQUEST_BUDGET` (100).

## 14. Business-description fixes (GMB-AUTOFIX-P2)

Owner-approved changes to **one** Google profile field: the business description. **Disabled by default**
(`GMB_FIX_ENABLED=false` in every environment). Live Google testing and enabling the flag are a separately
authorised release activity: deploy, owner reconnect, a single live run on a Sendlo-owned test profile, then the
flag. Owner decisions D1–D6 are recorded in `audits/AI_GMB_AUDIT_AUTOFIX_READINESS.md` §0.

### 14.1 Pieces

| Piece | Where | Notes |
|---|---|---|
| Google write | `GoogleBusinessProfileClient.patch_location_description` | `PATCH {business-information}/locations/{id}?updateMask=profile.description[&validateOnly=true]`, body `{"profile": {"description": …}}`. The mask is a constant (`DESCRIPTION_UPDATE_MASK`); only a bare `locations/{id}` resource is accepted; there is no generic field PATCH |
| Read-back | `get_location_profile` | readMask `name,title,languageCode,categories,storefrontAddress,serviceArea,profile,metadata` (`metadata.hasPendingEdits` for Google's review) |
| Tables | `gmb_audit_fixes`, `gmb_audit_fix_events` (migration `f7c2a9d4e1b6`, parent `e4d1b6c3a5f8`) | Additive, exact downgrade (tested) |
| Proposals and decisions | `app/services/fix/service.py`, `app/api/v1/audit_fixes.py` | API side; reads Google once when a proposal is created, never writes |
| Validator and AI | `app/services/fix/description.py` | Shared by AI output and owner text; never rewrites text |
| Paid gate | `app/services/fix/entitlement.py` | Shared `entitlement:{user_id}` cache via `get_entitlement`, fail closed |
| Worker | `app/workers/gmb_fix_worker.py` → `app/services/fix/executor.py` | The only Google writer for descriptions; DB polling, no RabbitMQ |

### 14.2 Lifecycle

```
GENERATING ─► PROPOSED ─(owner consent)─► APPROVED ─► EXECUTING ─► APPLIED
     │           │  │                         │           ├──► ACCEPTED_PENDING_GOOGLE ─► APPLIED | REVERTED_BY_GOOGLE | FAILED(pending_review_timeout)
     ▼           │  └─► SUPERSEDED (regenerate) ▼          ├──► UNKNOWN ─(read only)─► APPLIED | APPROVED (requeue) | STALE
   FAILED        ▼                          CANCELLED     ├──► STALE (Google value changed: never overwritten)
             REJECTED / EXPIRED                           └──► FAILED (definitive, or attempts exhausted → owner retry)
```

Every transition appends an event (`from_status`, `to_status`, actor `OWNER|WORKER|SYSTEM`, value-free code).
Events never contain profile text.

### 14.3 Rules (confirmed owner decisions)

- **Eligibility.** Only Action Center items for PRF_002–005 and REL_001–003. The location must be owned,
  connected, verified and inside its content window. For those items, while the flag is on, the item's `fix.mode`
  is `AI_PROPOSAL`; with the flag off it is exactly the P1 shape.
- **Paid gate** (AI proposal creation and approval; never re-checked by the worker):
  - active entitlement → allowed;
  - missing or inactive → 403 `PLAN_REQUIRED`;
  - Redis error, malformed or invalid entry → 503 `ENTITLEMENT_UNAVAILABLE`.

  There is no extra staleness guard; the platform's semantics apply (trials and the 3-day past-due grace count as
  active).
- **Quota.** `GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH` (default 20; 0 disables AI) per location per UTC
  calendar month.
  - Every provider call counts, including failures and regenerations. Owner text, edits, approval and execution
    never count.
  - Enforced by counting `ai_requested_at` rows in the same transaction as the insert, under
    `SELECT … FOR UPDATE` on the location row. The unit is committed **before** the provider call.
  - Limit reached → 429 `PROPOSAL_LIMIT_REACHED` with `resets_at`. Index `(gmb_location_id, ai_requested_at)`.
- **Grounding.** Inputs are Google's name, categories, locality, service area, current description and language,
  plus the owner's business context and active services. Customer review text is never an input.
- **Validator** (AI output and owner text alike, again at approval and again in the worker):
  - ≤ 750 characters;
  - no URLs, emails, phone numbers or HTML;
  - no promotional, ranking or superlative claims;
  - not ≥ 30% capitals;
  - every number must appear in the trusted facts;
  - no keyword stuffing (locality more than twice, a repeated 3-word phrase, a word 5+ times);
  - language consistency;
  - no forbidden topics.

  Rejected owner text → 422 with one `{code, field, message}` per rule. Rejected AI output → one more provider,
  then FAILED (`validation_failed`).
- **Same facts everywhere** (follow-up audit M3). Create, owner edit, approval and the worker all validate with
  `validation_facts(...)`:
  - a fresh `get_location_profile` read (name, categories, locality, service area, language), read and never
    stored;
  - the fix's recorded before-value as the current description;
  - the owner's Sendlo context and services.

  The same text therefore gets the same verdict at every step. If Google's facts can't be read (an error or a
  malformed answer), the API refuses with 502 `FACTS_UNAVAILABLE` (nothing saved or approved) and the worker
  defers without writing. A malformed read is never interpreted as "the description changed".
- **Idempotent replay** (follow-up audit L1). A replayed `Idempotency-Key` is answered only after the action's
  ownership and the location's eligibility, including a detached (deleted) account, have been checked again, and
  only through the owner-scoped fix query.
- **Approval.** Needs `expected_version`, `approved_value_hash` (SHA-256 of the normalised text the owner saw) and
  `consent: true`. Stale version → 409 `VERSION_CONFLICT`; different text → 409 `VALUE_CHANGED`; expired proposal
  → 409 `PROPOSAL_EXPIRED`. The consent record (`approved_by`, `approved_at`, `consent_text_version`, the hash) is
  stored.
- **Expiry.** Unapproved proposals expire after `GMB_FIX_PROPOSAL_MAX_AGE_DAYS` (7). An expired proposal cannot
  be approved or executed.

### 14.4 Execution and reconciliation (worker)

**Claim.** APPROVED → EXECUTING with a lease token, `attempt_count + 1`. A partial unique index allows one
EXECUTING fix per location.

**Re-checks, before any Google call:**
- the flag is on;
- consent is recorded and the approved text matches its hash;
- the update mask is the code constant;
- the content window is open;
- the location still belongs to the consenting user;
- the account is not deleted (detached identity) and is connected;
- the owner is not restricted (unknown restriction state → defer);
- `google_location_resource` is present and within its window → otherwise `LOCATION_CONTENT_EXPIRED`;
- the profile is verified.

**Sequence:**
1. Read the current description. If it equals the approved text → reconcile as applied (no write). If it differs
   from `before_hash` → STALE (no write).
2. Re-validate against fresh facts.
3. `validateOnly=true`. A 400/422 → FAILED `google_rejected` (nothing changed).
4. Set `google_request_started_at` and **commit**.
5. PATCH.
6. Read back.

**Read-back outcomes:**

| Read-back | Result |
|---|---|
| New value, no pending edits | APPLIED (content expiry = min(existing, applied + 30 d)) |
| New value, pending edits | ACCEPTED_PENDING_GOOGLE, rechecked at 1 h / 6 h / daily up to 30 days |
| Original value, pending edits | ACCEPTED_PENDING_GOOGLE |
| Original value, no pending edits | Bounded requeue |
| Anything else | STALE |

After a pending period, Google settling on a different value is REVERTED_BY_GOOGLE, which is **never
re-applied**.

**Errors:**

| Error | Result |
|---|---|
| 401 | One forced refresh and one retry |
| `invalid_grant` | FAILED `google_auth_failed` (not retryable; the account is retired by the OAuth service) |
| 403 / 404 / 400 | FAILED (definitive) |
| 429 | Requeue at ≥ `Retry-After` |
| 5xx / timeout / transport **after the marker** | UNKNOWN, resolved only by reading |
| Same, before the marker | Requeue with backoff (60 s, 120 s, 240 s) |
| Sendlo OAuth client misconfiguration (`invalid_client`, redirect mismatch, …) | Requeue with backoff, recorded as `google_oauth_configuration` in the event log: nothing was sent, and the grant and consent stay valid. On exhaustion it follows the next row, never a permanent failure (follow-up audit L2) |
| Attempts exhausted (`GMB_FIX_MAX_ATTEMPTS` = 3) | FAILED `attempts_exhausted` (owner may retry the same consented text) |

**Edit budget.** Every Google write request (validateOnly included) takes one unit of a Redis per-location
budget: ≤ `GMB_FIX_EDITS_PER_MINUTE_PER_LOCATION` (6; Google allows 10). Exhausted, or Redis down → defer without
spending an attempt.

**Sweeps** (every pass, flag on or off, no Google call):
- PROPOSED past expiry → EXPIRED;
- APPROVED with expired content → EXPIRED;
- GENERATING older than `GMB_FIX_GENERATION_TIMEOUT_SECONDS` → FAILED `generation_interrupted` (its quota unit
  stays spent);
- dead leases → APPROVED (or UNKNOWN if the write marker is set);
- content clearing at `content_expires_at` (values nulled, hashes kept);
- metadata deletion at `metadata_expires_at` (never an active fix; events cascade).

**After APPLIED.** One ordinary audit is queued (when none is running) so the Action Center can mark the item
VERIFIED_FIXED.

### 14.5 Retention and account deletion

- **Content** (`before_value`, `proposed_value`, `approved_value`) lives ≤ 30 days
  (`GMB_FIX_CONTENT_RETENTION_DAYS`). Reads hide it the moment it expires (`content_available: false`), before
  the sweep runs. Hashes are kept.
- **Metadata and events:** 12 months (`GMB_FIX_METADATA_RETENTION_DAYS`), subject to legal/privacy review.
- **Account deletion** (account-deletion decision D6, history retained, access removed):
  - `gmb_audit_fixes` and `gmb_audit_fix_events` are in `_RETAINED_TABLES` (counted, never deleted);
  - open fixes (GENERATING, PROPOSED, APPROVED, STALE, UNKNOWN) → CANCELLED `ACCOUNT_DELETED`, one event each;
  - EXECUTING / ACCEPTED_PENDING_GOOGLE are left to the worker, which fails them (`account_deleted`) with no
    Google call, because the credentials are destroyed;
  - fix reads exclude a detached (deleted) account, so neither the deleted identity, even with an unexpired
    access token, nor a newly registered user reaches retained fixes;
  - **every** `gmb` table has exactly one explicit policy in `admin_purge_service.TABLE_DELETION_POLICY` (follow-up
    audit M2): RETAINED, STOPPED, DELETED, CHILD_OF(parent) or EXEMPT(reason);
  - a test asserts the policy's keys equal the schema's tables, that child links cascade, that exemptions carry a
    reason, that every retained table is counted in the deletion report, and that the stop step touches exactly
    the STOPPED tables;
  - `gmb_post_series_create_keys` and `gmb_location_photo_batches` are RETAINED and counted. Their retention
    behaviour is unchanged; previously they were retained but not reported;
  - child tables without their own `gmb_location_id` (e.g. `gmb_post_google_actions`, `gmb_audit_fix_events`) are
    now counted through their parent, where they were previously reported as 0;
  - **H1 (2026-11-24):** the step result's `left_on_google.description_fixes` (and, counted separately since
    2026-12-16, `services_fixes`) counts what Sendlo wrote, or may have written, to Google: `applied` (APPLIED), `accepted_pending_google`, and `outcome_unknown` — every
    other fix that is or ever was UNKNOWN / ACCEPTED_PENDING_GOOGLE (from the event log) without a later read
    proving it isn't live, plus a write in flight. An UNKNOWN fix cancelled by the step stays `outcome_unknown`:
    cancelling stops the work, it doesn't resolve what Google did. Derived from durable state: repeated runs
    report the same numbers unless the fix worker moved a fix in between. An ACCEPTED_PENDING_GOOGLE fix is not
    cancelled; the worker's reconcile then fails it `account_deleted` without calling Google, and the next report
    lists it under `outcome_unknown` instead of `accepted_pending_google` (the total is unchanged; it is never
    reported as not live);
  - the same step now runs for the manual admin hard delete too (H1.1a), which previously never called it;
  - **H1.3 / H-1:** `POST /gmb/oauth/connect`, the OAuth callback, location discovery, location enable,
    automation settings and consent grants refuse a restricted owner (403 `ACCOUNT_RESTRICTED` / redirect
    `reason=account_restricted`; UNKNOWN fails closed with 503). The callback checks after burning the state and
    before exchanging the code. "Restricted" covers an open request, an account locked by a hard delete, and an
    account deleted within auth-service's tombstone window, so a still-valid pre-lock token can't reconnect a
    deleted identity. Limits: the gate only bites with `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED=true` (the
    admin hard delete refuses to run otherwise); disabling and revoking stay open.
    `upsert_by_google_user_id`'s rules are unchanged.
- **Location cascade:** deleting a location removes its fixes and events, like audits and actions.
