# Sendlo AI Ads Manager — Backend Audit, Architecture and Implementation Readiness Report

| | |
|---|---|
| Date | 2026-10-18 |
| Repository state audited | `main` at `c344c8b` (plus unrelated uncommitted GMB image-retry work in `gmb-service/`, not touched) |
| Type | Discovery, audit and design only. **No implementation has started.** |
| Design detail | [`docs/architecture/15-ads-architecture.md`](architecture/15-ads-architecture.md) (components, diagrams, data model, API, agents) |
| ADRs (Proposed) | [0010 service boundary](architecture/decisions/0010-ads-service-boundary.md) · [0011 budget authority](architecture/decisions/0011-central-ad-budget-authority.md) · [0012 autonomy and LLM boundary](architecture/decisions/0012-ads-autonomy-and-llm-boundary.md) |

Labels used: **[exists]** verified in code · **[extend]** existing code to be extended additively · **[new]** to be built · **[blocked]** depends on something missing · **[unverified]** could not be confirmed from an official source on the date checked.

---

## 1. Executive summary

- **Sendlo has no advertising capability today.** A repository-wide search
  found no Google Ads or Meta Marketing API code, no ad-account model, no
  pixel/conversion tracking, no click-ID capture, and no ads SDK dependency.
- **None of the existing OAuth grants can be reused for ads.** Instagram
  uses Instagram Login on `graph.instagram.com`; those tokens can't call the
  Marketing API. GMB holds only `business.manage`. Ads needs new grants:
  Facebook Login for Business with `ads_management`/`ads_read` (plus
  `business_management` where needed) on a Business-type Meta app, and
  Google OAuth with the `adwords` scope on a Google Cloud project approved
  for the Google Ads API.
- **There's a lot to reuse:** the service skeleton and shared library,
  Fernet-encrypted token columns, the OAuth state/callback pattern, the
  WhatsApp durable-outbound state machine (with the `UNKNOWN` rule), GMB's
  consent and Google-action audit tables, payment-service's audit log and
  minor-unit money convention, `ai-lib`'s text/image routers with
  structured output and safety-refusal handling, MinIO storage, the event
  bus, and notification-service's rules engine.
- **Three structural gaps matter most:** (1) no workspace/tenant model —
  ads will be single-owner until ADR 0008 is built; (2) no conversion
  measurement anywhere, so "optimize for leads" has nothing reliable to
  optimize on until Phase 4; (3) no real metrics/tracing (no-op), which
  is a risk for a money-moving system.
- **Policy finding:** Google Business Profile API data that gmb-service
  stores is subject to Google's rule that it may not be used "outside of
  your Business Profile project" and must be deleted within 30 days.
  Ads must not copy it. Owner-authored data is fine to reuse.
- **External access has changed recently.** Google Ads developer tokens
  were retired on 2026-09-09; access is now granted per Google Cloud
  project (Explorer → Basic needs brand verification → Standard needs a
  manual audit and Required Minimum Functionality). Meta's tiers are now
  "Limited" and "Full"; managing other businesses' ad accounts needs
  Advanced Access through App Review, and Business Integration System User
  tokens need Tech Provider status.
- **Recommendation:** one new `ads-service` (schema `ads`), with a central
  Postgres-backed Budget Authority and append-only ledger, a durable
  publishing outbox, LLMs used only as schema-bound proposal generators,
  and three authority modes (Draft / Approval / Autopilot with explicit,
  bounded grants).
- **Go/no-go:** **GO** for Phase 0 (external applications, policy/legal
  checks, decisions — no code) and, once D-1/D-2/D-4 are decided, Phase 1
  (connections, read-only). **NO-GO** for anything that spends money
  (Phase 3+) until Phase 0's external approvals and open verifications are
  done.

## 2. Current architecture verified from source

12 FastAPI services + `shared-lib` + `ai-lib`, one Postgres (schema per
service, no cross-schema FKs), one RabbitMQ topic exchange (`sendlo.events`),
one Redis, one MinIO, Nginx as the only public entry point, Docker Compose
deployment, CI test gate only (`docs/architecture/00-current-state.md`,
re-verified there 2026-10-12; spot-checked again here).

| Area | Finding | Evidence |
|---|---|---|
| Agent instructions | Canonical file is `AGENTS.md` (no `AGENT.md`); this report adds §13 to it | `AGENTS.md` |
| Services / schemas | 12 schemas created at volume init; no `ads` schema | `infra/postgres/init-schemas.sql` |
| Routing | One Nginx vhost with per-service `location /api/v1/<svc>` blocks; no `/api/v1/ads` | `infra/nginx/conf.d/sendlo.conf:144-372` |
| Auth | HS256 JWT, `sub` only, no role or tenant claim; `build_current_user_id_dependency` | `shared-lib/sendlo_shared/security/jwt.py`, `security/dependencies.py:54` |
| Tenancy | No workspace/org entity. "workspace" in code means `user_id` (e.g. analytics maps `workspace_id=event.user_id`) | `analytics-service/app/services/event_mapper.py:80`; `review-service/app/models/business.py:1-10` |
| Service-to-service auth | Shared-secret credentials for admin and peer calls | `shared-lib/sendlo_shared/security/service_credential.py:41-82` |
| Instagram OAuth | Instagram Login, `graph.instagram.com/v21.0`, scopes `instagram_business_basic,…_manage_messages,…_manage_comments` | `instagram-service/app/core/config.py:58-73` |
| Google OAuth (GMB) | `openid email …/auth/business.manage`; `google_user_id` globally unique per `gmb_accounts` | `gmb-service/app/core/config.py:69-71`; `gmb-service/app/models/gmb_account.py:40` |
| Google OAuth (auth) | Sign-in only (profile/email) | `auth-service/app/services/google_oauth_client.py` |
| WhatsApp | Graph `graph.facebook.com/v21.0`, creator-supplied system-user token | `whatsapp-service/app/core/config.py:48` |
| OAuth state | `oauth_states` with `state` unique, `expires_at`, `used_at`, `platform` (web/ios/android) | `gmb-service/app/models/oauth_state.py` |
| Encryption | `EncryptedString` (single Fernet key, no key versioning); dev default keys with no production guard in instagram/gmb (audit F-06) | `shared-lib/sendlo_shared/security/encryption.py:32-50`; `gmb-service/app/core/config.py:93`; `instagram-service/app/core/config.py:166` |
| Events | `BaseEvent` with `event_id`, `event_version`, `correlation_id`; 52 events; no `ads.*` | `shared-lib/sendlo_shared/event_bus/events.py:38-57` |
| Outbox patterns | webhook `events`, payment `webhook_events`, review `review_outbox`, WhatsApp `whatsapp_outbound_sends` | `00-current-state.md` §3 |
| External-write state machine | `QUEUED→SENDING→SENT/FAILED/UNKNOWN`; `UNKNOWN` never auto-retried; stale-claim recovery | `whatsapp-service/app/models/enums.py:60-72`; `whatsapp-service/app/repositories/whatsapp_outbound_send_repository.py:22-28,119-151` |
| Row-locking | `FOR UPDATE` / `SKIP LOCKED` used throughout gmb-service workers | e.g. `gmb-service/app/repositories/gmb_audit_schedule_repository.py:101` |
| Redis | idempotency locks, rate limits, temp payloads | `shared-lib/sendlo_shared/redis/__init__.py:54-90` |
| Plan usage gate | Atomic Redis Lua gate + release; not durable, not a money ledger | `shared-lib/sendlo_shared/usage/gate.py:1-25,141-190` |
| Feature flags per plan | Fixed `FEATURE_PATHS` registry; no `ads.*` | `shared-lib/sendlo_shared/feature_registry.py:20-38` |
| Money | `Integer` minor units + `String(3)` currency | `payment-service/app/models/payment.py:35-36` |
| Audit logs | payment `audit_log` (append-only, FK-free); GMB `gmb_post_google_actions` (REQUESTED row committed before Google call, `safe_error`) | `payment-service/app/models/audit_log.py`; `gmb-service/app/models/gmb_post_google_action.py` |
| Consent | `gmb_reply_automation_consents`: append-only, per location, partial-unique active row | `gmb-service/app/models/reply_automation_consent.py` |
| AI layer | `ai-lib`: OpenAI/Gemini/xAI text, OpenAI/Gemini image, sequential fallback router, `json_schema` structured output, token counts best-effort, error taxonomy incl. `SAFETY_REFUSAL`; **no cost tracking, no rate limiting** | `ai-lib/README.md`; `ai-lib/sendlo_ai/providers/base.py:21-62`; `ai-lib/sendlo_ai/errors.py:22-51` |
| Output validation | GMB post validator: structural/plausibility checks, ungrounded price/offer/statistic regexes — explicitly "not factuality verification" | `gmb-service/app/services/ai/post_validation.py:1-60,113-160` |
| Media | **No standalone Media Service.** Image generation, validation (`inspect_image`), storage (`MinioObjectStorage`, opaque keys) live in gmb-service; bounded attempts (`GMB_POST_IMAGE_MAX_ATTEMPTS=2`) | `gmb-service/app/services/image/*`; `gmb-service/app/core/config.py:411`; `shared-lib/sendlo_shared/storage/__init__.py:58` |
| Video | None anywhere | search |
| Business data | review `businesses` + versioned `business_context_versions` (services, products, areas served, tone, keywords); GMB `gmb_business_context` (owner/admin-authored), `gmb_owner_services` (owner-authored); GMB `gmb_locations` profile fields are **Google Content** with 30-day expiry | `review-service/app/models/business_context.py`; `gmb-service/app/models/business_context.py`; `gmb-service/app/models/gmb_owner_service.py:1-14`; `gmb-service/app/models/gmb_location.py` docstring |
| Analytics | Event-sourced daily metrics; client events allowlist; `link.clicked` reserved, never produced; no conversion tracking | `analytics-service/app/services/client_event_service.py`; `shared-lib/sendlo_shared/event_bus/events.py:264-271` |
| GBP performance | Audit collector reads GBP Performance metrics (calls, website clicks…) — useful only inside the GBP project | `gmb-service/app/services/audit/collector.py:80-87,345` |
| Notifications | Rules engine (event/schedule → template → email/in-app/push); thin product integration | `notification-service/app/services/rules_engine_service.py`; `00-current-state.md` §7 |
| Admin | Audited proxy to `/internal/*`; clients exist for 7 services (none for gmb/whatsapp) | `admin-service/app/clients/` |
| Logging | No automatic secret redaction in `sendlo_shared.logging`; services rely on discipline | search of `shared-lib/sendlo_shared/logging` |
| Observability | Tracing/metrics are no-ops | `00-current-state.md` §10 |
| CI | Tests only, real Postgres/Redis/RabbitMQ/MinIO; no lint/type stage; no deploy automation | `.github/workflows/ci.yml:1-30` |
| Idempotency header | `Idempotency-Key` header precedent | `payment-service/app/api/v1/checkout.py:38` |
| Error envelope | `errors[{code,message}]` | `docs/frontend-integration/05-errors-realtime-pagination-uploads.md:28` |
| Frontend/mobile | Not in this repo; contracts only in `docs/frontend-integration/` | `AGENTS.md` §3 |

## 3. Existing reusable components

| Need | Reuse | Status |
|---|---|---|
| Service skeleton, config, DB, Redis, events, responses | `sendlo_shared.app_factory.create_app`, `build_base(schema)` | [exists] |
| Token encryption | `EncryptedString` with a new ads-specific key | [exists] / [extend] for key guard + rotation |
| OAuth CSRF state + mobile redirects | gmb/instagram `oauth_states` + `INSTAGRAM_CONNECT_*_REDIRECT_URL` pattern | [exists] — copy pattern |
| "Already connected elsewhere" protection | `_ALREADY_CONNECTED_MESSAGE` uniqueness pattern | [exists] — copy pattern |
| Publishing outbox / ambiguous outcomes | WhatsApp `whatsapp_outbound_sends` state machine | [exists] — copy pattern |
| External-write audit | `gmb_post_google_actions` (REQUESTED before call, outcome after) | [exists] — copy pattern |
| Consent / autopilot grant | `gmb_reply_automation_consents` | [exists] — copy pattern |
| Append-only audit | payment `audit_log` | [exists] — copy pattern |
| Worker claiming | `FOR UPDATE SKIP LOCKED` + heartbeat + SIGTERM | [exists] |
| Event outbox → bus | review `review_outbox` + `review-event-publisher` | [exists] — copy pattern |
| LLM text + structured output | `sendlo_ai.ProviderRouter`, `json_schema` | [exists] |
| Image generation + refusal handling | `sendlo_ai.ImageRouter`, GMB image pipeline | [exists]; domain-free helpers should be lifted into `ai-lib`/`shared-lib` [extend] |
| Image validation | `gmb-service/app/services/image/image_validation.py` (pure) | [exists] — candidate to lift |
| Object storage | `sendlo_shared.storage.MinioObjectStorage` + new `ad-creatives` bucket | [exists] / [extend] |
| AI provider config owned by Super Admin | review-service `ai_provider_configs` read by gmb (`remote_provider_config.py`) | [exists] — reuse |
| Owner business facts | review `business_context_versions`, GMB `gmb_business_context` + `gmb_owner_services` | [exists] — needs new `/internal` read endpoints [extend] |
| Plan gating | `Plan.features` + `FEATURE_PATHS` (add `ads.enabled`) | [extend] |
| Usage limits for AI generations | `sendlo_shared.usage` metric registry (add e.g. `monthly_ad_generations`) | [extend] |
| Notifications | notification-service rules on new `ads.*` events | [extend] |
| Admin operations | admin-service proxy + new permission codes (`ads.read`, `ads.emergency_stop`) | [extend] |

## 4. Gaps and blockers

| # | Gap | Impact | Severity |
|---|---|---|---|
| G-1 | No Google Ads / Meta Marketing integration of any kind | Everything is new | Expected |
| G-2 | Existing Meta and Google grants can't be used for ads | New apps/permissions/approvals needed | **Blocker (external)** |
| G-3 | No workspace/tenant/RBAC (ADR 0008 not built) | Single-owner ads only; no teammates/agency roles | High; [blocked] for team features |
| G-4 | No conversion measurement (no tag, no CAPI, no click-ID capture, no landing pages, no lead inbox) | Can't optimize on leads/sales reliably | **High** — drives Phase 4 |
| G-5 | GBP API Content can't be reused outside the GBP project | Prefill from GMB profile fields restricted | High (policy) |
| G-6 | Tracing/metrics no-op; no alerting | Money-moving failures may go unnoticed | High |
| G-7 | Single Fernet key, no rotation; dev-default keys not guarded (F-06) | Credential risk for high-value ad tokens | High |
| G-8 | Access tokens are stateless (F-02): revoked sessions still work until `exp` | Budget increase from a stolen token | Medium — mitigate with step-up re-auth for budget increases |
| G-9 | Client-controlled `X-Forwarded-For` weakens IP rate limits (F-01) | Abuse of generation endpoints | Medium |
| G-10 | No LLM cost tracking or per-tenant caps in `ai-lib` | Runaway generation cost | Medium |
| G-11 | No standalone media service; no video | Video creatives out of MVP | Medium |
| G-12 | No deployment automation | Manual deploys of a new service + workers | Medium |
| G-13 | No integration framework | Connections built inside ads-service, contract-compatible | Low (by design) |
| G-14 | Committed credential files still tracked (`secrets/`) | Unrelated to ads, but must not be repeated | Existing |

## 5. Current versus proposed architecture

| Concern | Today | Proposed |
|---|---|---|
| Ads platforms | None | `ads-service` with Google Ads + Meta adapters behind one protocol |
| Ads OAuth | None | New Google (`adwords`) and Meta (Facebook Login for Business) grants, encrypted, owner-scoped |
| Budget | Platform plan quotas only (Redis) | Central Budget Authority + Postgres ledger (ADR 0011) |
| External writes | Per-service patterns | One `platform_operations` outbox following the WhatsApp state machine |
| AI | Per-domain generators via `ai-lib` | Same, plus planner/creative/explainer generators in ads-service, schema-bound (ADR 0012) |
| Autonomy | Per-location GMB consent | Per-campaign authority modes + autopilot grants |
| Metrics | Event-sourced analytics | Ads performance snapshots in `ads` (platform truth), `ads.*` summary events to analytics later |
| Conversions | None | Phase 4: platform-native lead forms/calls + guided tag setup; Phase 6: server-side CAPI / offline import |

Diagrams: `15-ads-architecture.md` §4–§8.

## 6. Recommended service boundaries

See ADR 0010 and `15-ads-architecture.md` §3–§4. Summary:

- **New:** `ads-service` (API + workers), schema `ads`, Nginx `location /api/v1/ads`, MinIO bucket `ad-creatives`.
- **Additive changes elsewhere (later phases, each separately approved):**
  - review-service and gmb-service: one `/internal/*` read endpoint each for owner-authored business facts.
  - shared-lib: `ads.*` event classes; `ads.enabled` feature path; ads usage metric; optional encryption-key-rotation helper.
  - ai-lib: optionally lift domain-free image validation/aspect helpers out of gmb-service.
  - notification-service: rules/templates for `ads.*` events.
  - admin-service: ads client, permission codes, emergency-stop proxy.
  - CI: add `ads-service` to the matrix.
- **Unchanged:** auth, instagram, webhook, payment, automation, whatsapp, usage, analytics (until optional Phase 4 consumption).

## 7. Google Ads and Meta Ads integration requirements

All checked **2026-10-18** against official documentation unless marked.

### Google Ads API

| Requirement | Detail | Source |
|---|---|---|
| Current version | v26 released 2026-10-14 (v25.x through Sep 2026). Versions sunset regularly; v21/v22 sunset reminders were posted Jun/Sep 2026 | [release notes](https://developers.google.com/google-ads/api/docs/release-notes), [sunset dates](https://developers.google.com/google-ads/api/docs/sunset-dates) |
| Access model | **Developer tokens were sunset on 2026-09-09.** Access is now per Google Cloud project, applied for from the project's Google Ads API Overview page. Sending a token header is optional and ignored. A manager account is no longer required except to link and manage several accounts | [dev-token page](https://developers.google.com/google-ads/api/docs/get-started/dev-token) (updated 2026-10-15), [developer blog 2026-09](https://ads-developers.googleblog.com/2026/09/new-onboarding-experience-for-google-ads-api.html) |
| Access levels | Test (test accounts, 15k ops/day) → Explorer (production 2,880 ops/day; **no account creation, user management, planning or billing services**) → Basic (15k/day; needs **brand verification** of the Cloud project; automated review) → Standard (unlimited; manual audit ~10 business days; must meet RMF) | [access levels](https://developers.google.com/google-ads/api/docs/api-policy/access-levels) (updated 2026-10-14) |
| Required Minimum Functionality | Applies to Standard access. A **full-service** tool must support creating campaigns/ad groups/keywords/negatives, geo/language targeting, budgets, match types, **at least one conversion-tracking type**, Target CPA / Target ROAS / Maximize Conversions, account-level callouts; edit/pause/remove; and required reports. Specialized tools (e.g. Performance Max- or Smart-only) need only the features for those types | [RMF](https://developers.google.com/google-ads/api/docs/api-policy/rmf) (updated 2026-10-14) |
| OAuth | Google OAuth 2.0 with scope `https://www.googleapis.com/auth/adwords`; `login-customer-id` header when acting through a manager account | Google Ads API OAuth docs (scope widely documented; `login-customer-id` page not re-fetched — **[unverified on this date]**) |
| Budgets | `amount_micros` average daily budget; **campaign total budget** via `period=CUSTOM_PERIOD` + `total_amount_micros` for Demand Gen, PMax, Search, Standard Shopping, YouTube (needs start and end dates; can't be shared); budget type can't change after creation | [create budgets](https://developers.google.com/google-ads/api/docs/campaigns/budgets/create-budgets) |
| Overdelivery | Daily spend up to **2×** average daily budget; monthly up to **30.4×** | [Google Ads Help 6385083](https://support.google.com/google-ads/answer/6385083) |
| Reporting freshness | Clicks/impressions/cost ~1 h SLO; conversions ~3 h (last click) / ~15 h (other models); later changes for invalid traffic, late conversions, billing adjustments | [Google Ads Help 2544985](https://support.google.com/google-ads/answer/2544985) |
| Conversions | Google tag (+ Enhanced Conversions for Web), offline import (recommended: Enhanced Conversions for Leads), call conversions, store sales, adjustments | [conversions overview](https://developers.google.com/google-ads/api/docs/conversions/overview) (updated 2026-10-14). EEA consent fields not on that page — **[unverified]** |
| Third-party policy | One Google Ads account per end advertiser; be transparent about the company, services, **costs** and expected results; no unrealistic claims; ensure managed accounts follow policy; Google may contact customers | [Third-party policy](https://support.google.com/adspolicy/answer/6086450) |
| Validation | `validate_only` on mutates; partial-failure mode | Google Ads API docs (standard feature; not re-fetched) |

### Meta Marketing API

| Requirement | Detail | Source |
|---|---|---|
| Current version | Graph/Marketing API **v26.0** (2026-07-29); v25.0 (2026-02-18); Marketing API v24.0 available until 2026-10-06. Marketing API version auto-upgrade introduced 2026-07-29 | [changelog](https://developers.facebook.com/docs/graph-api/changelog) |
| App type and login | Business-type app; **Facebook Login for Business** with a configuration (`config_id`). Token types: user access tokens (short-lived) or **Business Integration System User** tokens (non-expiring by default, server-to-server, **web-only authorization**, **Tech Providers only**) | [FLfB](https://developers.facebook.com/docs/facebook-login/facebook-login-for-business) |
| Permissions | `ads_management`, `ads_read`; managing ad accounts **you don't own needs Advanced Access via App Review**; `business_management` where Business Manager assets are needed | [authorization](https://developers.facebook.com/docs/marketing-api/get-started/authorization) |
| Access tier | Marketing API Access Tier: **Limited** (default, dev) → **Full** (App Review + ≥500 Marketing API calls in 15 days with <15% errors). Business verification required for sensitive data | same |
| Rate limits | BUC per ad account/hour: `ads_management` 300 (Limited) / 100,000 (Full) + 40/active ad; `ads_insights` 600 / 190,000 + 400/active ad; account score 60 vs 9,000; **100 mutation QPS per app+account**; **ad set budget changes ≤ 4/hour**; **account `spend_cap` changes ≤ 10/day** | [rate limiting](https://developers.facebook.com/docs/marketing-api/overview/rate-limiting) |
| Special ad categories | Must be declared on every campaign (`NONE` if none): HOUSING, EMPLOYMENT, FINANCIAL_PRODUCTS_SERVICES (US/CA/Europe, restricted targeting), ISSUES_ELECTIONS_POLITICS (authorization; banned in EU since 2025-10-06). Advertisers outside those regions must still pass the field | [special ad category](https://developers.facebook.com/docs/marketing-api/audiences/special-ad-category) |
| Campaign structure | Legacy Advantage+ Shopping/App campaign APIs blocked in v25.0+ and on all versions from 2026-05-19; unified Advantage+ structure (Advantage+ budget, audience, placements) | [v25.0 changelog](https://developers.facebook.com/docs/graph-api/changelog/version25.0); third-party summary [ppc.land](https://ppc.land/meta-deprecates-legacy-campaign-apis-for-advantage-structure/) |
| Daily budget overdelivery | Reported as up to **75%** over daily on a day, weekly ≤ **7×** daily | **[unverified]** — official help page body not retrievable; secondary sources: [Jon Loomer](https://www.jonloomer.com/updates-to-meta-ads-budgeting/), [Zenvia](https://support.zenvia.com/kb/en/article/495315/daily-budget-how-it-works-and-what-to-do-about-value-fluctuation) |
| Lifetime budget / spend caps | Lifetime budget on campaign or ad set; campaign `spend_cap`; account `spend_cap` | Field names in Marketing API reference — exact "never exceeds" behavior **[unverified]**, verify in Phase 0 |
| Conversions | Conversions API (server events linked to a dataset; Limited Data Use processing options) | [Conversions API](https://developers.facebook.com/docs/marketing-api/conversions-api) |

### Platform limits versus Sendlo limits

| Platform limitation (can't be fixed by Sendlo) | Sendlo limitation (fixable) |
|---|---|
| Overdelivery within documented rules; reporting lag; restatements | No conversion measurement yet |
| Access approvals, brand/business verification, App Review timing | No tenancy; no metrics/tracing |
| Explorer can't use planning (Keyword Planner) | No video pipeline |
| Meta budget-change and spend-cap rate limits | No LLM cost tracking |
| Policy review of ads (approval can take time, can reject) | Single encryption key, no rotation |
| BISU tokens: Tech Provider only, web-only authorization | Mobile connect flow must open a browser |

## 8. Cross-platform budget allocation design

Full design in `15-ads-architecture.md` §6 and ADR 0011. Key points:

1. **Owner authorizes** a total, currency, dates, optional reserve and
   optional max daily spend. Stored on `budget_pools`, recorded as an
   `AUTHORIZE` ledger entry linked to an approval.
2. **Initial split** is proposed by the Planner with a rationale and
   confidence, then **clamped by deterministic rules**: minimum viable
   budget per platform (below it, recommend one platform instead of two),
   no platform without a ready account, a default bias toward the platform
   with working conversion tracking. With no account history, the plan
   says so and labels the split an assumption.
3. **Exposure, not nominal budget,** is checked: cumulative caps where the
   campaign type allows (Google total budget; Meta lifetime budget +
   campaign `spend_cap`), else daily budgets sized from the worst-case
   formula.
4. **Concurrency:** one transaction, `FOR UPDATE` on the pool row,
   idempotent ledger entries, decrease-before-increase ordering through
   the outbox, emergency-stop status checked inside the lock and by every
   worker claim.
5. **Reconciliation:** each sync compares reported spend with allocation
   and pacing; projects unreported spend over the lag window; detects
   drift (budget or status changed in the platform UI); acts through the
   Authority (reduce/pause/freeze) and notifies the owner.
6. **Currency:** one currency per pool. In the MVP an ad account whose
   currency differs from the pool is refused (`ADS_CURRENCY_MISMATCH`);
   no FX conversion (decision D-7). Each account's currency can't be
   changed after creation on either platform, so this is checked at link time.
7. **Delayed reporting / API failure recovery:** if a platform's spend
   hasn't synced within the freshness window, no increases are allowed
   anywhere in that pool; if a pause fails, it's retried with priority and
   escalated as `NEEDS_ATTENTION`.
8. **Taxes/billing:** not in the budget; owner pays the platform directly;
   Sendlo shows "excludes taxes" and never claims to know the billed amount.

**Residual risks** are listed in §11.

## 9. AI agent and deterministic worker design

See `15-ads-architecture.md` §9 and ADR 0012.

| Needs an LLM | Conventional code |
|---|---|
| Structuring the owner's free text into a brief draft | Field validation, provenance, missing-field detection |
| Campaign structure, targeting themes, keyword ideas, allocation rationale | Allocation bounds, campaign-type eligibility, account readiness |
| Headlines, descriptions, primary text, CTAs, image prompts | Character limits, asset specs, grounded-claims check, special-category detection, duplicate detection |
| Plain-language explanation of decisions | All optimization decisions, guardrails, rollback |
| — | Budget Authority, ledger, publishing, adapters, reconciliation, auth, tenancy |

**Minimum viable autonomy:** Approval mode only at launch (Phase 3); the
optimizer runs in "recommend" mode (decisions proposed, owner approves)
in Phase 5a; Autopilot with narrow grants (reallocate ≤ 20% within pool,
pause clear underperformers, rotate pre-approved variants) in Phase 5b,
only after recommend-mode decisions have been measured against outcomes.

**Creative safety:** grounded-facts list per brief (owner-confirmed
services, offers, prices); any price/discount/guarantee/statistic/
testimonial not in it fails validation (extends GMB's `_regex_hit_is_ungrounded`
approach); image refusals (`SAFETY_REFUSAL`) stop that slot rather than
retrying in a loop (current committed GMB behaviour; note that an
uncommitted GMB change in the working tree adds a safety retry — ads
should adopt whatever policy is finally approved there); asset
provenance recorded on every asset; owner rights attestation for uploads.

## 10. Proposed database schema and API contracts

Detailed in `15-ads-architecture.md` §10 (tables, constraints, ER diagram,
money/time conventions, retention) and §11 (endpoints, examples, error
codes). Highlights:

- Idempotency: `platform_operations.idempotency_key` UNIQUE; ledger
  `idempotency_key` UNIQUE; publish requests carry `Idempotency-Key`;
  platform resources keyed by deterministic `local_ref`.
- Monetary precision: BIGINT minor units + ISO-4217; raw Google micros kept.
- Concurrency: pool row lock; partial unique "one active allocation per
  platform per pool"; partial unique "ad account linked to one advertiser".
- Immutability: plan versions, approvals, grants, ledger, audit log.

## 11. Security, tenant isolation, financial controls and operational risks

| Risk | Type | Mitigation | Residual |
|---|---|---|---|
| Overspend beyond authorization by Sendlo logic | Financial | ADR 0011 (lock + exposure check + ledger) | Low |
| Platform overdelivery / reporting lag | Financial | Cumulative caps, reserve, auto-pause on projection | **Medium — inherent** |
| Owner edits budgets in platform UI | Financial | Drift detection each sync; adopt-or-revert prompt; pause if exposure exceeds pool | Medium |
| Pause fails during platform outage | Financial | Priority retries, `NEEDS_ATTENTION`, admin alert; can't be eliminated | Medium |
| Duplicate campaigns on retry | Financial/reliability | `local_ref` lookup before create; outbox idempotency; `UNKNOWN` → reconcile | Low |
| LLM invents claims/prices | Policy/legal | Grounded-facts validation; owner approval of exact text | Low–Medium |
| Ad policy rejection / account suspension | Platform | Pre-validation, special-category gating, regeneration caps, human escalation | Medium |
| Token theft | Security | Separate Fernet key, startup guard, no logging, revoke on disconnect, rotation (shared-lib change) | Medium until G-7 fixed |
| Cross-tenant access | Security | Owner + advertiser checks on every query; linked-account uniqueness | Low (single owner) |
| Stolen session raises budget | Security | Step-up re-auth (password/OTP) for authorization increases; notification on every change | Low–Medium |
| Platform API version sunset | Reliability | Version pinned in config; adapter contract tests; sunset calendar in runbook | Medium |
| Quota exhaustion (Explorer 2,880/day; Meta Limited tier) | Reliability | Per-account schedulers, header-based backoff, batch/stream reads | Medium until Basic/Full access |
| Silent failures (no metrics) | Operations | DB-backed ops dashboard via admin; heartbeats; anomaly events → notifications; recommend real metrics before Phase 5 | Medium |
| LLM cost overrun | Cost | Job caps, usage metric, token accounting | Low |
| Lead-quality fraud / click fraud | Financial | Phase 4+: lead-quality feedback, anomaly rules (CPC/CTR spikes); platforms' own invalid-traffic filtering | Medium |

## 12. Analytics and conversion-tracking requirements

| Capability | Status |
|---|---|
| Spend, impressions, reach, clicks, CTR, CPC from platforms | [new] Phase 3 (spend/status minimal) / Phase 4 (full) |
| Leads/conversions as reported by platforms | [new] Phase 4 — depends on the owner having conversion tracking |
| Platform-native conversions requiring no website work (Meta instant-form leads; Google lead-form / call assets) | [new] Phase 4 — recommended MVP measurement path; needs `leads_retrieval` (Meta) if Sendlo reads leads — **permission/scope to confirm in Phase 0** |
| Website conversion tag (Google tag / Meta pixel) | [proposed] guided setup + readiness check; Sendlo can't install it on the owner's site |
| Server-side events (Meta CAPI, Google Enhanced Conversions for Leads / offline import) | [proposed] Phase 6 — needs a Sendlo lead source (none exists), hashed PII handling, consent capture |
| Click-ID capture (gclid/fbclid) | [missing] — needs a Sendlo-hosted landing page or lead endpoint |
| Lead quality feedback | [proposed] owner marks leads qualified/unqualified → offline conversion adjustment (Phase 6) |
| Consent handling | [missing] — required before any server-side event upload |
| ROAS | Only where the owner has reliable revenue data — not in MVP |
| Cross-platform comparison | Shown side by side with attribution labels; totals not summed as if identical |

Rules: optimize on the brief's objective; if conversion tracking isn't
healthy, the optimizer may pause clear waste but must not reallocate on
clicks and must say "insufficient data".

## 13. External approvals, credentials and configuration prerequisites

| Item | Owner | Blocks |
|---|---|---|
| Google Cloud project for Ads (separate from the GMB project recommended) with Google Ads API enabled | Druve Media | Phase 1 (Test access is automatic) |
| Brand verification of that Cloud project → **Basic** access | Druve Media | Phase 3 on real accounts (Explorer can't do planning/billing services and is capped at 2,880 ops/day) |
| OAuth consent screen with the `adwords` scope; Google OAuth app verification (the scope's sensitivity classification and verification path to be confirmed — **[unverified]**) | Druve Media | Phase 1 for external users |
| Decide whether **Standard** access/RMF is needed (only if ops > 15k/day) and whether Sendlo is a "full-service" or "specialized" tool | Product | Later scale |
| Google Ads test manager + test client accounts for development | Engineering | Phase 1 |
| Meta Business-type app (new, separate from the Instagram Login app recommended) | Druve Media | Phase 1 |
| Meta **Business Verification** of Druve Media | Druve Media | Advanced Access |
| Meta **App Review** for Advanced Access to `ads_management`, `ads_read` (+ `business_management`, `leads_retrieval` if used) with screencasts | Druve Media | Phase 3 for owners' accounts |
| Meta **Tech Provider** onboarding (needed for BISU tokens) — or use user tokens | Druve Media | Token strategy (D-4) |
| Meta Marketing API **Full** access tier (≥500 calls/15 days, <15% errors) | Engineering via test accounts | Production rate limits |
| Privacy policy / terms updates covering ads data, AI generation and automated changes | Legal | Phase 3 |
| Legal review of GBP-data reuse (D-6), third-party-policy fee transparency (D-8), and tax wording | Legal | Phase 2/3 |
| New secrets (never committed): `ADS_TOKEN_ENCRYPTION_KEY`, Google OAuth client, Meta app ID/secret/config ID | DevOps | Phase 1 |

## 14. Dependencies on existing Sendlo services

| Service | Dependency | Change needed | When |
|---|---|---|---|
| auth-service | JWT verification only | None (step-up re-auth may reuse existing OTP/password endpoints — confirm) | Phase 1 |
| review-service | Owner business context, AI provider config | New `/internal` read endpoint for business context | Phase 2 |
| gmb-service | Owner-authored context + owner services; image helpers | New `/internal` read endpoint; optional lift of image helpers | Phase 2 |
| payment-service | Plan feature `ads.enabled` | Seed plan features (data, not code) | Phase 1 |
| shared-lib | Events, feature path, usage metric | Additive | Phases 1–3 |
| ai-lib | Text/image routers | Possibly lifted image helpers | Phase 2 |
| notification-service | Approval/anomaly/re-auth notifications | New rules + templates | Phase 3 |
| admin-service | Ops visibility, emergency stop | New client + permissions | Phase 3 |
| analytics-service | Optional ads summary metrics | Consume `ads.*` | Phase 4+ |
| Nginx / Compose / CI | New service + workers | Additive config | Phase 1 |

## 15. Testing and observability strategy

Testing (matches the repo's real-infrastructure philosophy):

- **Budget Authority:** property-based tests of the exposure invariant;
  concurrent-allocation tests against real Postgres (N parallel requests
  must never exceed the pool); idempotent replays of every ledger entry type.
- **Outbox:** state-machine tests incl. crash after send (→ `UNKNOWN`),
  stale-claim recovery, decrease-before-increase ordering, emergency-stop
  cancellation.
- **Adapters:** contract tests with fake transports and recorded
  sanitized fixtures; error-mapping tables; no network in CI.
- **Sandbox runs:** Google Ads test accounts (Test access) and Meta
  development-tier test ad accounts, manually triggered, never in CI,
  never with real spend.
- **AI:** fake routers in CI; golden tests for validators (ungrounded
  price, special-category text, length limits); bounded-attempt tests.
- **Security:** token never in logs/responses (log capture assertions);
  cross-owner access tests on every route; callback state replay tests.
- **CI:** add `ads-service` to the matrix.

Observability:

- Structured logs with `campaign_id`, `operation_id`, `correlation_id`; no tokens or ad copy.
- DB-derived health: queued/`UNKNOWN`/`NEEDS_ATTENTION` operation counts,
  oldest queued age, last successful sync per account, pools near cap —
  surfaced in `/health` dependencies (review RC-9 pattern) and admin.
- `ads.anomaly.detected` → notification-service to owner and an ops channel.
- Recommendation: wire real metrics (the no-op hooks) before Autopilot (Phase 5b).

## 16. Phased implementation plan

The candidate sequence was adjusted on evidence: **spend and status
sync must ship with publishing (Phase 3), not after it**, because the
Budget Authority's reconciliation can't work without reported spend.
Full reporting and conversion measurement stay in Phase 4.
**Recommend one platform first in Phase 3** (decision D-3).

| Phase | Deliverables | Likely files/services | Prerequisites | Tests | Rollout | Acceptance criteria |
|---|---|---|---|---|---|---|
| **0 — Access, policy, decisions** (no code) | Google Cloud project + Test access; Meta Business app; verification and App Review submissions started; legal review (D-6, D-8); decisions D-1…D-13 recorded; Phase 0 verifications (Meta lifetime-budget/spend-cap semantics, Google total-budget overdelivery, `login-customer-id`, `leads_retrieval`) | docs only | Owner approval of this report | — | — | Every D-item decided; every [unverified] item verified or accepted as a risk; test accounts usable |
| **1 — Domain, connections, readiness (read-only)** | `ads-service` skeleton, `ads` schema (advertisers, oauth_states, connections, ad_accounts, audit log), Google + Meta OAuth, account discovery, link/unlink, readiness checks, disconnect/revoke, token refresh worker, Nginx route, CI entry, `ads.enabled` feature path; **no write APIs to platforms** | new `ads-service/`; `infra/postgres/init-schemas.sql`; `infra/nginx/conf.d/sendlo.conf`; `docker-compose*.yml`; `.github/workflows/ci.yml`; `shared-lib` (feature path, events) | Phase 0, D-1, D-2, D-4 | OAuth state, encryption, ownership, linking uniqueness, no-token-in-logs | Flag `ADS_ENABLED=false`; internal accounts only | Owner can connect both platforms with test accounts, see readiness; zero platform writes possible (no write code path exists) |
| **2 — Briefs, planning, creatives, preview (no publish)** | Brief intake + prefill (owner-authored only), Planner, Creative Agent, compliance validator, preview, Draft mode, generation caps, `/internal` reads on review/gmb, creative storage bucket | `ads-service`; review-service + gmb-service (one internal endpoint each); `ai-lib` (optional helpers) | Phase 1, D-6 | Validator golden tests, bounded attempts, provenance | Internal + friendly owners | A plan + creatives are produced for 10 sample businesses with zero ungrounded claims passing validation; plans state assumptions |
| **3 — Budget Authority, approval, safe publishing (one platform)** | Budget pools/allocations/ledger, approvals, `platform_operations` outbox + publish worker, paused-create-then-enable, minimal spend/status sync, reconciliation worker, emergency stop (campaign/advertiser/global), notifications, admin visibility | `ads-service`; notification-service rules; admin-service client; shared-lib events | Phase 2; Basic (Google) or Advanced+Full (Meta) access for the chosen platform; D-3, D-5, D-7 | Concurrency/property tests, crash/`UNKNOWN` tests, sandbox publish | `ADS_WRITES_ENABLED` off by default; allow-list of owners; low budget caps | No allocation ever exceeds authorization under concurrent load tests; publishing retries create no duplicates; emergency stop pauses all campaigns within one worker cycle; sandbox campaign end-to-end |
| **3b — Second platform** | Second adapter, cross-platform pools, decrease-before-increase, partial-failure UX | `ads-service` | Second platform's approvals | Cross-platform allocation tests | Allow-list | `PARTIALLY_ACTIVE` handled; cross-platform exposure invariant holds |
| **4 — Performance + conversion measurement** | Full ingestion, normalized reporting with attribution labels, freshness, tracking-health checks, platform-native lead/call conversions, guided tag setup, analytics events | `ads-service`; optionally analytics-service | Phase 3; D-10 | Restatement handling, time-zone dates | Gradual | Reported spend matches platform UI within the documented lag for sandbox accounts; tracking-health flags correct |
| **5a — Optimizer in recommend mode** | Analyzer, policy engine v1, decisions + explanations, owner approval of decisions | `ads-service` | Phase 4; D-12 | Guardrail tests, replay on historical snapshots | Allow-list | Decisions never violate guardrails in replay; owners can approve/reject |
| **5b — Bounded Autopilot** | Grants, auto-apply within scope, rollback watcher, anomaly auto-pause | `ads-service` | 5a outcomes reviewed; real metrics wired | Grant-scope tests, rollback tests | Opt-in per campaign | No autopilot action outside grant scope; revoke takes effect before the next worker cycle |
| **6 — Experiments, advanced attribution** | Experiments, server-side conversions (CAPI / Enhanced Conversions for Leads), lead-quality feedback, consent capture, optional landing pages | `ads-service` (+ possible new lead-capture surface) | Phase 5; consent/legal | Experiment statistics tests | Opt-in | Experiments only declare winners above confidence threshold |

## 17. Estimated complexity and major risks per phase

Relative sizing only; no dates (team capacity unknown).

| Phase | Complexity | Major risks |
|---|---|---|
| 0 | M (calendar-bound, external) | App Review rejection; brand/business verification delays; policy answers unfavorable for GBP-data reuse |
| 1 | M | OAuth edge cases (multiple accounts/managers, Meta asset selection), mobile redirect flow for web-only BISU |
| 2 | L | Creative quality; ungrounded claims; image refusals; LLM cost |
| 3 | XL | Money correctness, partial failures, platform rejections, reconciliation correctness — **highest risk** |
| 3b | L | Cross-platform ordering, differing semantics |
| 4 | L | Attribution differences, restatements, owners without tracking |
| 5a | M | Thresholds too tight/loose |
| 5b | L | Autonomy trust; reverting at the right time |
| 6 | XL | Consent, PII hashing, landing pages, statistics |

## 18. Unresolved questions and decisions requiring your input

| # | Decision | Recommendation |
|---|---|---|
| D-1 | Approve `ads-service` as a new service (ADR 0010) | Approve |
| D-2 | Ownership: ship single-owner under `user_id` + `advertiser_id` now, or build the ADR 0008 workspace module first | Single-owner now; reserve `workspace_id`; workspaces before any team/agency feature |
| D-3 | Which platform first in Phase 3 | Whichever external approval lands first; Google is likely faster (Basic access is automated after brand verification) but Meta has larger SMB reach in India — your call |
| D-4 | Meta token strategy: Tech Provider + BISU tokens (non-expiring, web-only) vs user tokens (short-lived, re-auth burden) | Pursue Tech Provider; fall back to long-lived user tokens with re-auth prompts |
| D-5 | Business model: owner's own ad accounts and billing (recommended) vs Sendlo-managed accounts/reselling (agency model, money handling, tax, Google third-party policy) | Owner-owned accounts only |
| D-6 | May Google-sourced GBP fields be shown as prefill suggestions for ads? | Legal review; until then owner-authored data only |
| D-7 | Currency: single currency per pool, refuse mismatched accounts (no FX) | Yes for MVP |
| D-8 | Which Sendlo plans include ads, and Sendlo's fee model (must be disclosed under Google's third-party policy) | Product decision |
| D-9 | Retention periods for ledger/audit (financial records) and conversion PII | Legal decision |
| D-10 | MVP conversion path: platform-native lead forms/calls vs website tag vs Sendlo landing page | Platform-native first |
| D-11 | Video creatives in scope? | Out of MVP (no video pipeline exists) |
| D-12 | Initial guardrail values (`15-ads-architecture.md` §7) | Accept as starting proposal, revisit with data |
| D-13 | Step-up re-authentication for budget increases | Yes |
| D-14 | Separate Google Cloud project and Meta app from the existing GMB/Instagram ones | Yes — isolates review status and blast radius |

## 19. Go / no-go assessment

| Scope | Verdict | Conditions |
|---|---|---|
| Phase 0 (applications, legal, decisions) | **GO** | Approval of this report |
| Phase 1 (read-only connections) | **GO after D-1, D-2, D-4, D-14** | Test access + test accounts available |
| Phase 2 (drafts, no publishing) | **GO after Phase 1 + D-6** | — |
| Phase 3+ (anything that can spend money) | **NO-GO today** | Platform access approved for production; Phase 0 verifications done; D-3/D-5/D-7 decided; Budget Authority concurrency tests passing; emergency stop proven in sandbox |

---

### Sources (checked 2026-10-18)

- Google Ads API: [access levels](https://developers.google.com/google-ads/api/docs/api-policy/access-levels), [developer token / new onboarding](https://developers.google.com/google-ads/api/docs/get-started/dev-token), [new onboarding blog](https://ads-developers.googleblog.com/2026/09/new-onboarding-experience-for-google-ads-api.html), [token applications update](https://ads-developers.googleblog.com/2026/02/an-update-on-google-ads-api-developer.html), [release notes](https://developers.google.com/google-ads/api/docs/release-notes), [sunset dates](https://developers.google.com/google-ads/api/docs/sunset-dates), [RMF](https://developers.google.com/google-ads/api/docs/api-policy/rmf), [create budgets](https://developers.google.com/google-ads/api/docs/campaigns/budgets/create-budgets), [conversions overview](https://developers.google.com/google-ads/api/docs/conversions/overview)
- Google Ads Help: [daily budget limits](https://support.google.com/google-ads/answer/6385083), [data freshness](https://support.google.com/google-ads/answer/2544985), [third-party policy](https://support.google.com/adspolicy/answer/6086450)
- Meta: [Marketing API authorization](https://developers.facebook.com/docs/marketing-api/get-started/authorization), [Facebook Login for Business](https://developers.facebook.com/docs/facebook-login/facebook-login-for-business), [rate limiting](https://developers.facebook.com/docs/marketing-api/overview/rate-limiting), [Graph API changelog](https://developers.facebook.com/docs/graph-api/changelog), [v25.0 changelog](https://developers.facebook.com/docs/graph-api/changelog/version25.0), [special ad categories](https://developers.facebook.com/docs/marketing-api/audiences/special-ad-category), [Conversions API](https://developers.facebook.com/docs/marketing-api/conversions-api)
- Secondary (used only where marked [unverified]): [Jon Loomer — Meta budgeting](https://www.jonloomer.com/updates-to-meta-ads-budgeting/), [Zenvia — daily budget](https://support.zenvia.com/kb/en/article/495315/daily-budget-how-it-works-and-what-to-do-about-value-fluctuation), [ppc.land — Advantage+ deprecation](https://ppc.land/meta-deprecates-legacy-campaign-apis-for-advantage-structure/)
- Google Business Profile API content policy: quoted verbatim in `gmb-service/app/models/gmb_location.py` (not re-fetched for this report).
