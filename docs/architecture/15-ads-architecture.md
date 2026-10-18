# 15 — AI Ads Manager Architecture (PROPOSED — NOT IMPLEMENTED)

> **Status: proposal only (2026-10-18).** Nothing in this document exists in
> code. No `ads` schema, service, route, event, worker, or dependency has
> been created. Every component below is labelled **[exists]**,
> **[extend]**, **[new]** or **[blocked]**. The audit evidence, platform
> research, risks, phased plan and the decisions awaiting owner approval
> are in [`docs/ADS_MANAGER_READINESS_REPORT.md`](../ADS_MANAGER_READINESS_REPORT.md).
> ADRs: [0010](decisions/0010-ads-service-boundary.md) (service boundary),
> [0011](decisions/0011-central-ad-budget-authority.md) (budget authority),
> [0012](decisions/0012-ads-autonomy-and-llm-boundary.md) (autonomy and LLM boundary) — all **Proposed**.

## 1. What this capability is

A business owner states a goal, a budget and a duration. Sendlo builds a
structured campaign brief, plans Google Ads and/or Meta Ads campaigns,
generates copy and creatives, validates them, shows a preview, publishes
under one of three authority modes (Draft / Approval / Autopilot), syncs
performance, and makes bounded, explained adjustments. The owner's **own**
ad accounts, with the owner's **own** billing, are used throughout. Sendlo
is never the advertiser of record and never pays an ad platform.

## 2. Hard invariants

These are the rules every later phase must keep. Each one is enforced in
deterministic code, never by a prompt.

| # | Invariant | Enforced by |
|---|---|---|
| I-1 | No money is allocated, increased or moved except through the Budget Authority, inside one Postgres transaction that locks the campaign's budget pool row. | `BudgetAuthority` service + `SELECT … FOR UPDATE` on `ads.budget_pools` |
| I-2 | The sum of worst-case platform exposure across platforms never exceeds `authorized_total − reserve`. | Checked inside the same transaction before any allocation row is written |
| I-3 | The authorized total only increases through an owner action carrying an approval record. Autopilot can never raise it. | `approvals` row required by `authorize_increase()`; optimizer has no code path to it |
| I-4 | Every external mutation goes through the durable `platform_operations` outbox with a unique idempotency key. Nothing calls a platform's write API from a request handler or from the LLM layer. | Outbox worker is the only holder of the adapter's write methods |
| I-5 | An ambiguous outcome (`UNKNOWN`) is never blindly retried. It is resolved by reading platform state. | Same rule as `whatsapp_outbound_sends` (`whatsapp-service/app/models/enums.py:60-72`) |
| I-6 | When budget moves between platforms, the decrease is confirmed on the platform before the increase is sent. | Operation dependency (`depends_on_operation_id`) in the outbox |
| I-7 | The LLM never decides spend limits, authorization, tenant access or whether to publish. Its output is structured data that deterministic validators accept or reject. | Schema validation + policy engine; see §9 |
| I-8 | Credentials never leave the ads-service process boundary, never reach a log, an event, a flow definition, an LLM prompt or an API response. | ADR 0005; `EncryptedString` columns; logging discipline |
| I-9 | Each ad account is linked to at most one Sendlo advertiser at a time. | Partial unique index on `ad_accounts(platform, external_account_id) WHERE linked` |
| I-10 | An emergency stop always wins: it freezes the pool, cancels queued increases, and enqueues pause operations ahead of everything else. | `budget_pools.status = FROZEN` checked on every allocation and every worker claim |

## 3. Service boundary and placement

**Recommendation: one new service, `ads-service` (schema `ads`), organized
internally as modules** — the same modular-monolith-inside-a-service shape
ADR 0007 uses for tightly coupled data. Reasons (full argument in ADR 0010):

- It handles **real money through third-party billing** and makes
  **external writes** — the same risk profile that justified splitting out
  `payment-service` and `webhook-service` (`01-platform-architecture.md` §5).
- It needs **different OAuth grants** from the existing channel services.
  `instagram-service` uses Instagram Login (`graph.instagram.com`, scopes
  `instagram_business_*`, `instagram-service/app/core/config.py:58-73`);
  those tokens cannot call the Marketing API. `gmb-service` holds
  `business.manage` only (`gmb-service/app/core/config.py:69-71`). Mixing
  ads scopes into either would widen a production-critical service's blast
  radius and break AGENTS.md §5.
- Budgets, plans, creatives, platform resources and the ledger are densely
  related (real FKs help); splitting them across services would recreate
  the cross-schema-reference problem ADR 0007 avoids.

`integration-service` (the proposed connector framework,
`07-integration-architecture.md`) **does not exist**. Waiting for it would
block this work for no immediate benefit. Ad-account connections are
therefore built inside `ads-service`, **but conform to the connector
contract shape** (workspace/owner-scoped Connection row, credentials only
by connection ID, metadata-only read API), so they can move to
`integration-service` later without a contract change.

### Internal modules

| Module | Responsibility | LLM? | Status |
|---|---|---|---|
| `connections` | OAuth for Google Ads and Meta, token storage/refresh/revocation, ad-account discovery, readiness checks | No | [new] |
| `briefs` | Low-input intake, prefill from existing Sendlo data with provenance, brief versions | Structuring free text only | [new] |
| `planning` | Campaign Planner Agent → validated `CampaignPlan` version | Yes, bounded | [new] |
| `creative` | Copy and image generation, spec validation, policy pre-checks, variants | Yes, bounded | [new], reuses `ai-lib` |
| `compliance` | Deterministic platform spec + policy pre-validation, special-category detection | No (LLM may flag, never clear) | [new] |
| `budget` | Budget Authority, ledger, allocations, exposure math, reconciliation | **Never** | [new] |
| `publishing` | `platform_operations` outbox, executors, partial-failure recovery | No | [new] |
| `platforms/google_ads`, `platforms/meta_ads` | Adapters behind one `AdPlatformAdapter` protocol | No | [new] |
| `performance` | Ingestion, normalized metrics, attribution metadata | No | [new] |
| `optimization` | Performance Analyzer, Optimization Decision Engine, experiments | Explanations only | [new] |
| `authority` | Modes, approvals, autopilot grants, emergency stop | No | [new] |
| `audit` | Append-only `ads_audit_log`, activity feed | Plain-language summaries optional | [new] |

### Workers (separate containers, same image — existing rule)

| Worker | Role |
|---|---|
| `ads-job-worker` | Claims queued AI jobs (brief structuring, plan generation, creative generation) with `FOR UPDATE SKIP LOCKED`, bounded attempts |
| `ads-publish-worker` | Claims `platform_operations`, calls adapters with no DB transaction held open, records `SUCCEEDED`/`FAILED`/`UNKNOWN`, recovers stale claims to `UNKNOWN` |
| `ads-sync-worker` | Polls status + performance per ad account on a schedule, upserts snapshots, advances sync cursors |
| `ads-reconciliation-worker` | Resolves `UNKNOWN` operations by reading platform state; compares desired vs observed budgets/status; compares reported spend to allocations; raises anomalies |
| `ads-optimizer-worker` | Phase 5 only: runs the policy engine on due campaigns, writes decisions, enqueues operations only through the Budget Authority |
| `ads-event-publisher` | Drains `ads.ads_outbox` → `sendlo.events` (review-service pattern) |
| `ads-token-refresh-worker` | Proactive refresh / health check of connections (instagram `token-refresh-worker` pattern) |

All workers use the existing filesystem heartbeat (`sendlo_shared.health.run_heartbeat`)
and SIGTERM handling (review-service RC-9 pattern).

## 4. Service and data ownership

```mermaid
flowchart TB
    subgraph Existing["Existing services (unchanged unless marked)"]
        Auth["auth-service [exists]\nJWT identity (sub only)"]
        GMB["gmb-service [exists]\nGBP OAuth (business.manage)\nowner context, owner services, images"]
        Review["review-service [exists]\nbusinesses, business_context_versions\nai_provider_configs"]
        Pay["payment-service [exists]\nSendlo plans/entitlements"]
        Notif["notification-service [extend: new rules]"]
        Analytics["analytics-service [extend: consume ads.* later]"]
        Admin["admin-service [extend: ads proxy + permissions]"]
        Nginx["Nginx [extend: /api/v1/ads]"]
    end

    subgraph AdsSvc["ads-service [new] — schema ads"]
        Conn["connections"]
        Briefs["briefs"]
        Plan["planning (LLM)"]
        Creative["creative (LLM)"]
        Compl["compliance (deterministic)"]
        Budget["budget authority + ledger\n(deterministic, authoritative)"]
        Pub["publishing outbox"]
        Perf["performance"]
        Opt["optimization"]
        Authz["authority: modes, approvals,\nautopilot grants, e-stop"]
    end

    AILib["ai-lib / sendlo_ai [exists]\ntext + image routers"]
    MinIO[("MinIO [exists]\nnew bucket: ad-creatives")]
    PG[("Postgres [exists]\nnew schema: ads")]
    MQ[["RabbitMQ sendlo.events [exists]\nnew ads.* events"]]
    GAds["Google Ads API v26 [external]"]
    MetaAPI["Meta Marketing API v26.0 [external]"]

    Nginx --> AdsSvc
    AdsSvc -->|JWT verify only| Auth
    Briefs -.->|"owner-authored data only,\nvia new /internal read (Phase 2)"| GMB
    Briefs -.->|"owner-authored context,\nvia new /internal read (Phase 2)"| Review
    AdsSvc -.->|entitlement cache read| Pay
    Plan & Creative --> AILib
    Creative --> MinIO
    AdsSvc --> PG
    AdsSvc -->|ads.* events| MQ
    MQ --> Notif & Analytics
    Admin -->|audited /internal/*| AdsSvc
    Pub -->|only writer| GAds & MetaAPI
    Perf -->|read| GAds & MetaAPI
```

Ownership rules:

- `ads` schema is owned by ads-service only. No other service reads it.
- ads-service never reads another schema. Reuse of GMB/Review data is via
  new, narrow `/internal/*` read endpoints on the owning service (additive),
  authenticated with `sendlo_shared.security.service_credential`.
- **Google Business Profile API Content is not copied into ads.** The GBP
  API policy bars using Content "for use outside of your Business Profile
  project" and caps storage at 30 days (verbatim quote and locked decision:
  `gmb-service/app/models/gmb_location.py` docstring). Owner-authored data
  (`gmb_business_context`, `gmb_owner_services`, review-service
  `business_context_versions`) is Sendlo-owned and may be offered as
  prefill. Google-sourced fields (address, phone, website, categories,
  hours, `service_items`) may only be **shown to the owner as a suggestion
  to re-type or confirm**, and whether even that is permitted is an open
  legal/policy question (readiness report §18, D-6).

## 5. Diagram — campaign creation and publishing

```mermaid
sequenceDiagram
    autonumber
    actor Owner
    participant API as ads-service API
    participant Job as ads-job-worker
    participant AI as ai-lib (LLM)
    participant Val as compliance (deterministic)
    participant BA as Budget Authority
    participant Out as platform_operations
    participant PW as ads-publish-worker
    participant G as Google Ads API
    participant M as Meta Marketing API

    Owner->>API: POST /ads/briefs (goal, budget, dates, platforms)
    API->>API: merge prefill (owner-authored only), record provenance per field
    API-->>Owner: brief v1 + missing_fields[] (progressive questions)
    Owner->>API: POST /ads/briefs/{id}/confirm
    Owner->>API: POST /ads/campaigns/{id}/plans:generate
    API->>Job: enqueue PLAN job (202)
    Job->>AI: Planner prompt + JSON schema
    AI-->>Job: structured CampaignPlan
    Job->>Val: schema + platform specs + policy + budget bounds
    alt invalid
        Val-->>Job: rejection reasons
        Job->>AI: at most one repair attempt (bounded)
    end
    Job->>API: plan version N (PROPOSED, validation report)
    Owner->>API: GET /ads/campaigns/{id}/preview
    Owner->>API: POST …/plans/N/approve {plan_hash}
    API->>BA: authorize(total, reserve, currency) + allocate(per platform)
    BA-->>API: ledger entries + allocations (one txn, pool row locked)
    Owner->>API: POST /ads/campaigns/{id}/publish (Idempotency-Key)
    API->>Out: enqueue ordered ops (create PAUSED → attach → enable)
    PW->>Out: claim op (SKIP LOCKED)
    PW->>G: mutate (validate_only first, then real), resources created PAUSED
    PW->>M: create campaign/ad set/ad with status PAUSED
    PW->>Out: SUCCEEDED / FAILED / UNKNOWN (+ external ids)
    PW->>Out: final ENABLE ops only when every required resource on that platform exists
    API-->>Owner: status ACTIVE / PARTIALLY_ACTIVE / FAILED + activity log
```

Publishing rules:

1. **Everything is created paused**, then enabled in a final step per platform.
   A half-built campaign never serves.
2. Google: every mutate is first sent with `validate_only=true`; the real
   call follows only if validation passes.
3. Each platform resource has a deterministic Sendlo `local_ref`
   (e.g. `campaign:{id}:google:adgroup:2`) stored with the external ID. On
   retry, the worker looks up the resource by `local_ref` / name tag before
   creating, so a retry can't create a duplicate.
4. **Partial success across platforms** is a normal state
   (`PARTIALLY_ACTIVE`), not an error to roll back. The owner sees which
   platform failed and why. The failed platform's allocation stays
   reserved (not spendable elsewhere) until the owner retries, edits, or
   releases it. Auto-moving it to the working platform is an
   optimizer decision that requires a grant, never automatic on failure.
5. Creative rejection by a platform makes that variant `REJECTED_BY_PLATFORM`.
   Regeneration is a new creative job with a hard per-campaign cap
   (proposed 3 regenerations per variant slot, 10 per campaign). Reaching
   the cap stops and asks the owner. No loop.

## 6. Diagram — cross-platform budget allocation and enforcement

```mermaid
flowchart TB
    Owner["Owner authorizes ₹X total\n(approval record, I-3)"] --> Pool
    subgraph BA["Budget Authority — one Postgres txn, pool row FOR UPDATE"]
        Pool["budget_pools\nauthorized_total, reserve,\nmax_daily, currency, status"]
        Check{"Σ worst-case exposure\n≤ authorized − reserve ?\npool not FROZEN ?"}
        Ledger["budget_ledger_entries\n(append-only, idempotency_key UNIQUE)"]
        Alloc["budget_allocations\n(per platform: cap, platform setting,\nworst-case exposure)"]
    end
    Pool --> Check
    Req["Allocation request\n(plan approval, owner edit,\noptimizer decision)"] --> Check
    Check -->|no| Reject["reject: BUDGET_EXCEEDED\n(nothing written)"]
    Check -->|yes| Ledger --> Alloc
    Alloc --> Ops["platform_operations\n(decrease ops first, I-6)"]
    Ops --> GSet["Google: campaign total budget\n(CUSTOM_PERIOD, total_amount_micros)\nelse daily ≤ cap ÷ (2 × days) bound"]
    Ops --> MSet["Meta: lifetime_budget on campaign/ad set\n+ campaign spend_cap"]
    GSet & MSet --> Report["platform-reported spend\n(lagged, restated)"]
    Report --> Recon["ads-reconciliation-worker\nreported vs allocated vs estimated"]
    Recon -->|"projected overrun"| Freeze["reduce / pause via Budget Authority\n(or FROZEN + alert)"]
```

### Exposure model (deterministic)

For each platform allocation, **worst-case exposure** is what the platform
could charge under its documented delivery rules if Sendlo did nothing
further:

| Platform budget type | Worst-case exposure used by the check | Source |
|---|---|---|
| Google campaign **total budget** (`period=CUSTOM_PERIOD`, `total_amount_micros`, needs start+end date; available for Search, PMax, Demand Gen, Standard Shopping, YouTube) | `total_amount` (platform-enforced cumulative cap — **verify in Phase 0 that overdelivery credits never exceed it**) | developers.google.com/google-ads/api/docs/campaigns/budgets/create-budgets |
| Google **average daily** budget `d` | `min(2·d × remaining_days, 30.4·d × remaining_months)` — Google may spend up to 2× daily on a day and 30.4× in a month | support.google.com/google-ads/answer/6385083 |
| Meta **lifetime** budget `L` on campaign or ad set | `L` (+ any already-spent amount) — **verify in Phase 0** | Meta docs (lifetime budget) |
| Meta **daily** budget `d` | `1.75·d` per day, `7·d` per week — **reported by secondary sources; official page not retrievable on 2026-10-18 — unverified** | readiness report §7 |

**Preference: use platform cumulative caps (Google total budget, Meta
lifetime budget + campaign `spend_cap`) whenever the campaign type allows,**
because they make the platform itself enforce the allocation. Daily
budgets are used only when a cumulative cap is unavailable, and are sized
from the worst-case formula, not the nominal value.

### What Sendlo can and cannot guarantee

- Sendlo **can** guarantee that its own allocations never exceed the owner's
  authorization (I-1/I-2) and that it never instructs a platform to spend
  more than the allocation's worst case.
- Sendlo **cannot** guarantee a real-time hard cap on platform billing.
  Spend reporting lags (Google: cost ~1 hour SLO; conversions ~3–15 hours;
  later restatements for invalid traffic and billing adjustments). Meta has
  similar delays. Residual overspend risk exists when (a) a daily-budget
  campaign overdelivers within its documented limit, (b) an owner edits
  budgets directly in the platform UI, (c) a pause operation fails or is
  delayed during an outage. Mitigations: cumulative caps first, reserve
  buffer, reconciliation every sync, drift detection on observed platform
  budgets, and automatic pause when projected spend crosses the cap.
- **Taxes are outside the budget.** Platforms add applicable taxes (e.g.
  GST in India) on top of ad spend; the owner pays the platform directly.
  The UI must say "budget excludes taxes and platform fees".

### Four distinct money figures (never conflated)

| Figure | Meaning | Where stored |
|---|---|---|
| Authorized | Owner-approved ceiling for this Sendlo campaign | `budget_pools.authorized_total_minor` + ledger |
| Allocated / committed | What Sendlo has told each platform it may spend (and its worst case) | `budget_allocations` |
| Reported spend | Latest platform-reported cost, per resource per day, may be restated | `performance_snapshots.cost_minor` |
| Estimated spend | Reported + projected unreported spend for the lag window | computed, stored on reconciliation runs |
| Billed | What the platform invoices the owner, incl. tax | **not available to Sendlo** in general; out of scope |

## 7. Diagram — performance ingestion and optimization loop

```mermaid
flowchart LR
    Sched["ads-sync-worker\n(per ad account, cadence by state)"] --> GR["Google: GoogleAdsService.SearchStream\n(GAQL, account time zone)"]
    Sched --> MR["Meta: /insights\n(async jobs for large ranges)"]
    GR & MR --> Snap["performance_snapshots\n(upsert per resource/day,\nrevision++ on restatement,\nattribution settings recorded)"]
    Snap --> Norm["normalized view\n(common metrics + platform-specific JSONB)"]
    Norm --> Analyzer["Performance Analyzer (deterministic)\nwindows, confidence, data-quality flags"]
    Analyzer --> DQ{"data quality ok?\n(spend reported, conversions\ntracked, no anomaly)"}
    DQ -->|no| Hold["no budget action\nexplain: insufficient data / tracking issue"]
    DQ -->|yes| Policy["Optimization Decision Engine\n(policy rules + guardrails)"]
    Policy --> Decision["optimization_decisions\n(evidence snapshot, guardrail results)"]
    Decision --> Mode{"authority mode / grant scope"}
    Mode -->|Approval| Ask["notify owner → approve/reject"]
    Mode -->|Autopilot, within grant| BA["Budget Authority"]
    Ask -->|approved| BA
    BA --> Ops["platform_operations"]
    Ops --> Watch["post-change watch window\n→ revert decision if rollback criteria hit"]
    Decision -.-> Explain["LLM writes plain-language\nexplanation from the evidence\n(never changes the decision)"]
```

### Proposed optimization guardrails (initial values to validate, not truths)

| Guardrail | Proposed initial value | Why |
|---|---|---|
| Learning-period hold after launch or significant edit | 7 days, no budget shifts | Both platforms run a learning phase; edits reset it on Meta |
| Minimum evidence per arm before reallocating on CPA/CPL | ≥ 30 conversions **or** ≥ 2× target CPA spent with 0 conversions (for reduce/pause only) | Avoids acting on noise |
| Confidence for "winner" | Posterior P(better) ≥ 0.9 on the objective metric, same attribution basis | No "winner" from clicks when the goal is leads |
| Max shift per decision | 20% of remaining allocation of the losing side | Bounded steps |
| Cooldown between budget decisions on a campaign | 72 hours | Lets reporting settle (conversion lag up to ~15h + restatements) |
| Spend-data freshness required | Last successful sync for both platforms < 6 hours | No action on missing spend |
| Never increase on | a single day's result; clicks/CTR when objective is leads/sales and conversion tracking is healthy; any platform with a tracking-health flag | Requirement §6 |
| Rollback criteria | objective metric worsens > 30% over the 3 days after a change vs the 7 days before, with spend ≥ 1× target CPA | Revert decision, cooldown doubled |
| Anomaly auto-pause | spend rate > 3× expected hourly rate, or reported spend > 95% of allocation before 80% of the flight, or CPC > 5× trailing median | Pause first, explain, ask |
| Meta budget-change rate | ≤ 4 changes / hour / ad set (platform limit) — Sendlo policy: ≤ 1 / day | Platform rate limit, learning stability |

## 8. Diagram — approval, execution and failure recovery

```mermaid
stateDiagram-v2
    [*] --> QUEUED: enqueue (idempotency_key UNIQUE)
    QUEUED --> SENDING: claim (FOR UPDATE SKIP LOCKED)
    SENDING --> SUCCEEDED: platform confirmed
    SENDING --> FAILED_RETRYABLE: transient / rate-limited
    FAILED_RETRYABLE --> QUEUED: backoff, attempts < max
    FAILED_RETRYABLE --> FAILED: attempts exhausted
    SENDING --> FAILED: confirmed rejection (policy, validation, auth)
    SENDING --> UNKNOWN: timeout / no response / crash (stale claim recovery)
    UNKNOWN --> SUCCEEDED: reconciliation found resource / state matches
    UNKNOWN --> QUEUED: reconciliation proved it did not happen
    UNKNOWN --> NEEDS_ATTENTION: cannot determine → owner/admin
    QUEUED --> CANCELLED: emergency stop / superseded
    SUCCEEDED --> [*]
    FAILED --> [*]
```

Approval flow:

- **Draft mode** — plans and creatives are generated and previewable; the
  publish endpoint refuses (`ADS_MODE_DRAFT`).
- **Approval mode** — every launch, budget change and optimization
  decision waits for an `approvals` row that binds the owner's decision to
  a hash of the exact plan/decision content (approving v3 never approves v4).
- **Autopilot mode** — an `autopilot_grants` row (append-only, like
  `gmb.gmb_reply_automation_consents`) lists exactly which actions are
  pre-authorized (e.g. `REALLOCATE_WITHIN_POOL ≤ 20%`, `PAUSE_UNDERPERFORMER`,
  `ADD_CREATIVE_VARIANT_FROM_APPROVED_SET`) and the consent wording version.
  Anything outside the grant falls back to Approval mode.

Always require explicit owner approval, in every mode:

- Raising the authorized total, extending the end date, changing currency.
- Anything involving billing, payment methods or account-level spend caps
  (Meta account `spend_cap` affects all of the owner's campaigns and is
  limited to 10 changes/day).
- Special ad categories (housing, employment, financial products, social
  issues/elections/politics) or any sensitive targeting.
- A new objective, a new platform, or a new geography materially different
  from the brief.
- Any copy containing a price, discount, guarantee, statistic, testimonial,
  or claim not grounded in owner-confirmed brief facts.
- Brand-new creative concepts (Autopilot may only rotate variants from a
  set the owner already approved).
- Re-enabling a campaign after an emergency stop.

## 9. Agents and deterministic workers

The AI parts are **single-call, schema-constrained generators** run by a
job worker, not free-running agents. None holds a tool that can spend
money, publish, or read credentials.

| Component | Kind | Input → Output | May call | Must never |
|---|---|---|---|---|
| Brief Structurer | LLM (one call) | owner free text + prefill → `BriefDraft` JSON (objective, offering, geo, audience notes, missing_fields) | `ai-lib` text router | invent facts; every field it fills is marked `AI_SUGGESTED` until the owner confirms |
| Campaign Planner | LLM (one call + ≤1 repair) | confirmed brief + account readiness + historical metrics summary + **allowed** campaign types + budget bounds → `CampaignPlan` JSON (structure, targeting, keyword themes, allocation proposal with rationale and confidence) | `ai-lib` | set an allocation outside the deterministic bounds (validator clamps or rejects) |
| Creative Agent | LLM + image model | approved plan + brand context + grounded facts → copy variants per platform spec; image prompts | `ai-lib` text + image routers | write claims not in grounded facts; regenerate past caps |
| Compliance Validator | Deterministic | plan/creative → pass/fail + reasons | — | be overridden by an LLM |
| Budget Allocator (Authority) | Deterministic | allocation request → ledger + allocations or rejection | Postgres | — |
| Google Ads Executor / Meta Ads Executor | Deterministic | `platform_operations` row → platform call → outcome | adapter write methods | run outside the publish worker |
| Performance Analyzer | Deterministic | snapshots → windows, deltas, confidence, data-quality flags | — | — |
| Optimization Decision Engine | Deterministic policy (versioned) | analyzer output + guardrails + grant → `optimization_decisions` | Budget Authority (request only) | bypass the Authority or the grant |
| Decision Explainer | LLM (one call) | decision + evidence → plain-language text | `ai-lib` | alter the decision; text is display-only |
| Reconciliation Worker | Deterministic | outbox `UNKNOWN`s, desired vs observed, spend vs allocation → fixes / anomalies | adapter read methods | create resources |

Cost controls for LLM work (none exist in `ai-lib` today —
`ai-lib/README.md` "no billing/cost tracking"): per-campaign job caps,
per-advertiser daily generation caps (a new usage metric via
`sendlo_shared.usage`), token counts recorded from `AdapterResult`
(`ai-lib/sendlo_ai/providers/base.py:21-37`), and a per-job deadline using
`ProviderRouter`'s existing whole-chain deadline.

## 10. Data model (proposed; no migration created)

All tables in schema `ads`, built with `sendlo_shared.models.build_base("ads")`.
Money is **BIGINT minor units + `CHAR(3)` ISO-4217 currency** (extends
`payment-service`'s `amount: Integer` + `currency: String(3)` convention,
`payment-service/app/models/payment.py:35-36`, to BIGINT). Google's
`*_micros` values are also stored raw (`BIGINT`) where received, and
converted with integer arithmetic using the currency's exponent. Never floats.
All timestamps `timestamptz` UTC; platform report dates are stored as
`DATE` **in the ad account's time zone**, with the time zone recorded.

Ownership: every row carries `owner_user_id` (from the JWT `sub`, no FK —
existing convention) and the API exposes ownership through
`advertiser_id`, mirroring review-service's `businesses` choice
(`review-service/app/models/business.py:1-10`) so a later ADR 0008
`workspace_id` backfill is invisible to clients. `workspace_id UUID NULL`
is reserved on `advertisers` only.

```mermaid
erDiagram
    advertisers ||--o{ ad_platform_connections : owns
    ad_platform_connections ||--o{ ad_accounts : discovers
    advertisers ||--o{ campaign_briefs : has
    advertisers ||--o{ ad_campaigns : has
    campaign_briefs ||--o{ ad_campaigns : seeds
    ad_campaigns ||--o{ campaign_plan_versions : versions
    ad_campaigns ||--|| budget_pools : "has one"
    budget_pools ||--o{ budget_ledger_entries : records
    budget_pools ||--o{ budget_allocations : splits
    ad_campaigns ||--o{ creative_variants : uses
    creative_variants }o--o{ creative_assets : references
    ad_campaigns ||--o{ platform_resources : maps
    ad_campaigns ||--o{ platform_operations : executes
    platform_resources ||--o{ performance_snapshots : measures
    ad_campaigns ||--o{ optimization_decisions : proposes
    ad_campaigns ||--o{ approvals : records
    ad_campaigns ||--o{ autopilot_grants : grants
    ad_campaigns ||--o{ experiments : runs
    advertisers ||--o{ conversion_events : receives
    ad_accounts ||--o{ sync_cursors : tracks
```

| Table | Key columns | Constraints / notes |
|---|---|---|
| `advertisers` | id, owner_user_id, workspace_id NULL, display_name, country, time_zone, default_currency, status (`ACTIVE`/`STOPPED`) | index (owner_user_id) |
| `oauth_states` | as `gmb.oauth_states` + `platform`, `client_platform` (web/ios/android) | unique(state), short TTL, burned on use |
| `ad_platform_connections` | id, advertiser_id, platform (`GOOGLE_ADS`/`META_ADS`), external_principal_id, token_kind (`USER`/`BISU`), access_token **EncryptedString**, refresh_token **EncryptedString** NULL, token_expires_at, granted_scopes, status (`CONNECTED`/`REAUTH_REQUIRED`/`REVOKED`/`DISCONNECTED`), health JSONB, encryption_key_version | unique(advertiser_id, platform, external_principal_id) |
| `ad_accounts` | id, connection_id, advertiser_id, platform, external_account_id (Google customer id / Meta `act_…`), manager_customer_id NULL (Google `login-customer-id`), currency, time_zone, linked bool, readiness JSONB, readiness_checked_at | **partial unique (platform, external_account_id) WHERE linked** (I-9) |
| `campaign_briefs` | id, advertiser_id, version, status (`DRAFT`/`CONFIRMED`), objective, offering JSONB, geo JSONB, audience JSONB, landing_url, contact_method, total_budget_minor, currency, start_date, end_date, platforms TEXT[], field_provenance JSONB (`OWNER_ENTERED`/`OWNER_CONFIRMED_PREFILL`/`AI_SUGGESTED`) | unique(advertiser_id, id, version); confirmed versions immutable |
| `ad_campaigns` | id, advertiser_id, brief_id, brief_version, status, authority_mode (`DRAFT`/`APPROVAL`/`AUTOPILOT`), current_plan_version, publish_idempotency_key | status enum below |
| `campaign_plan_versions` | id, campaign_id, version, plan JSONB, plan_hash, allocation_proposal JSONB, assumptions JSONB, risks JSONB, estimates JSONB (ranges + method), validation_report JSONB, status (`PROPOSED`/`APPROVED`/`REJECTED`/`SUPERSEDED`), generation provenance (provider, model, prompt_version, input_hash, tokens) | unique(campaign_id, version); immutable after insert (ADR 0006 pattern) |
| `creative_assets` | id, advertiser_id, kind, storage_key, mime, width, height, sha256, origin (`AI_GENERATED`/`OWNER_UPLOADED`/`REUSED_SENDLO`), provenance JSONB, rights_attested_by_user_id, status | unique(advertiser_id, sha256) |
| `creative_variants` | id, campaign_id, plan_version, platform, format, fields JSONB, asset_ids UUID[], grounded_fact_refs JSONB, validation_report JSONB, status (`DRAFT`/`APPROVED`/`REJECTED_BY_OWNER`/`REJECTED_BY_PLATFORM`/`ACTIVE`/`PAUSED`), slot_key, regeneration_count | unique(campaign_id, slot_key, regeneration_count) |
| `platform_resources` | id, campaign_id, platform, ad_account_id, resource_type, local_ref, external_id NULL, parent_id, desired_state JSONB, observed_state JSONB, observed_at | unique(campaign_id, local_ref); partial unique(platform, ad_account_id, resource_type, external_id) WHERE external_id IS NOT NULL |
| `platform_operations` | id, campaign_id, platform, ad_account_id, operation_type, target_local_ref, payload JSONB (no secrets), idempotency_key, depends_on_operation_id NULL, priority, status, attempts, next_attempt_at, claimed_at, request_id, result JSONB, error_category, safe_error, actor_type, decision_id NULL, ledger_entry_id NULL | **unique(idempotency_key)**; index (status, priority, next_attempt_at) |
| `budget_pools` | id, campaign_id UNIQUE, currency, authorized_total_minor, reserve_minor, max_daily_minor NULL, starts_at, ends_at, status (`ACTIVE`/`FROZEN`/`CLOSED`), lock_version | CHECK(authorized_total_minor ≥ 0, reserve_minor ≥ 0) |
| `budget_allocations` | id, pool_id, platform, ad_account_id, platform_resource_id, cap_minor, platform_budget_type (`TOTAL`/`LIFETIME`/`DAILY`), platform_setting_minor, worst_case_exposure_minor, status (`PENDING`/`APPLIED`/`FAILED`/`SUPERSEDED`), operation_id | partial unique(pool_id, platform) WHERE status IN ('PENDING','APPLIED') |
| `budget_ledger_entries` | id, pool_id, entry_type (`AUTHORIZE`/`AUTHORIZE_INCREASE`/`AUTHORIZE_DECREASE`/`RESERVE`/`ALLOCATE`/`DEALLOCATE`/`SPEND_REPORTED`/`SPEND_RESTATED`/`RECONCILE`/`FREEZE`), platform NULL, amount_minor (signed), currency, idempotency_key, actor_type, actor_id, reason_code, approval_id, decision_id, operation_id | **append-only**; unique(idempotency_key); no UPDATE/DELETE grants in code |
| `performance_snapshots` | id, platform_resource_id, metric_date, account_time_zone, impressions, reach NULL, clicks, cost_minor, cost_micros NULL, conversions NUMERIC(18,4), conversion_value_minor NULL, platform_metrics JSONB, attribution JSONB, revision, fetched_at | unique(platform_resource_id, metric_date) upsert; previous revisions in `performance_snapshot_revisions` |
| `conversion_events` | id, advertiser_id, source, source_event_id, occurred_at, value_minor, currency, click_ids (hashed), user_data_hashed JSONB, consent JSONB, upload_status JSONB per platform | unique(advertiser_id, source, source_event_id); retention-limited (Phase 4/6) |
| `optimization_decisions` | id, campaign_id, policy_version, decision_type, evidence JSONB, proposed_change JSONB, guardrails JSONB, explanation TEXT, status (`PROPOSED`/`AWAITING_APPROVAL`/`APPROVED`/`APPLIED`/`REJECTED`/`EXPIRED`/`REVERTED`), reverts_decision_id | index (campaign_id, created_at) |
| `experiments` | id, campaign_id, hypothesis, arms JSONB, primary_metric, min_sample, status, result JSONB | Phase 6 |
| `approvals` | id, campaign_id, subject_type, subject_id, subject_hash, decision, actor_user_id, wording_version, created_at | append-only |
| `autopilot_grants` | id, campaign_id, scope JSONB, wording_version, granted_by_user_id, granted_at, revoked_at, revoked_by_user_id | partial unique(campaign_id) WHERE revoked_at IS NULL; never deleted |
| `sync_cursors` | id, ad_account_id, stream, cursor JSONB, last_success_at, consecutive_failures | unique(ad_account_id, stream) |
| `ads_audit_log` | id, entity_type, entity_id, action, actor_type, actor_id, payload JSONB (no secrets), created_at | append-only, FK-free (payment-service `audit_log` pattern) |
| `ads_outbox` | event outbox, review-service `review_outbox` shape | drained by `ads-event-publisher` |

`ad_campaigns.status`: `DRAFT → PLANNING → PENDING_APPROVAL → APPROVED →
PUBLISHING → ACTIVE | PARTIALLY_ACTIVE | FAILED → PAUSED ↔ ACTIVE →
COMPLETED | STOPPED`. Transitions only in one service function, with row lock.

Retention: tokens deleted on disconnect; `conversion_events` hashed PII
deleted after upload window + 90 days (proposal); ledger, approvals,
grants, audit log kept for the life of the advertiser + legal retention
(decision D-9).

## 11. API contract (proposed; nothing created)

Prefix `/api/v1/ads`, creator JWT (`build_current_user_id_dependency`,
`shared-lib/sendlo_shared/security/dependencies.py:54`), standard envelope
`{success, message, data, errors, metadata}`, `errors[{code, message}]`
(`docs/frontend-integration/05-errors-realtime-pagination-uploads.md`),
`Idempotency-Key` header on money-moving/publishing POSTs (as
`payment-service/app/api/v1/checkout.py:38`). Long work returns `202` +
a job/operation resource. Nginx gets one new `location /api/v1/ads`.

| Method & path | Purpose |
|---|---|
| `POST /ads/advertisers` · `GET /ads/advertisers` | create/list the owner's advertiser profile(s) |
| `POST /ads/connections/{platform}/oauth/connect` | returns `{authorization_url}`; `platform` = `google_ads`/`meta_ads` |
| `GET /ads/connections/{platform}/oauth/callback` | burns state, stores encrypted tokens, discovers accounts, redirects to client |
| `GET /ads/connections` · `POST /ads/connections/{id}/disconnect` | metadata only, never tokens; disconnect revokes on platform where supported |
| `GET /ads/connections/{id}/ad-accounts` · `POST /ads/ad-accounts/{id}/link` · `POST /ads/ad-accounts/{id}/unlink` | choose which ad account Sendlo may use |
| `GET /ads/ad-accounts/{id}/readiness` | permissions, billing set, account status, currency/time zone, conversion tracking, policy blockers |
| `GET /ads/advertisers/{id}/brief-prefill` | suggestions with provenance; Google-sourced fields excluded or marked per D-6 |
| `POST /ads/briefs` · `PATCH /ads/briefs/{id}` · `POST /ads/briefs/{id}/confirm` | progressive intake |
| `POST /ads/campaigns` | from a confirmed brief |
| `POST /ads/campaigns/{id}/plans:generate` | `202` → job |
| `GET /ads/jobs/{id}` | job status |
| `GET /ads/campaigns/{id}/plans/{version}` · `GET /ads/campaigns/{id}/preview` | plan, creatives, allocation, estimates as ranges, assumptions, risks |
| `POST /ads/campaigns/{id}/plans/{version}/approve` · `/reject` | body carries `plan_hash` |
| `POST /ads/campaigns/{id}/publish` | `Idempotency-Key`; `202` |
| `GET /ads/campaigns/{id}` · `GET /ads/campaigns/{id}/operations` | status incl. per-platform results |
| `GET /ads/campaigns/{id}/performance?from&to&granularity=day` | normalized + per-platform metrics, attribution labels, freshness |
| `GET /ads/campaigns/{id}/budget` | authorized / allocated / reported / estimated, per platform |
| `POST /ads/campaigns/{id}/budget/authorization` | owner changes the authorized total (`Idempotency-Key`) |
| `PUT /ads/campaigns/{id}/budget/allocations` | owner-specified split (goes through the Authority) |
| `POST /ads/campaigns/{id}/pause` · `/resume` · `/stop` | stop = emergency stop for this campaign |
| `POST /ads/advertisers/{id}/emergency-stop` | every campaign of the advertiser |
| `PUT /ads/campaigns/{id}/authority-mode` | `DRAFT`/`APPROVAL`/`AUTOPILOT` (autopilot requires a grant) |
| `POST /ads/campaigns/{id}/autopilot-grants` · `DELETE /ads/campaigns/{id}/autopilot-grants/current` | grant/revoke bounded authority |
| `GET /ads/campaigns/{id}/decisions` · `POST /ads/decisions/{id}/approve` · `/reject` | optimization review |
| `GET /ads/campaigns/{id}/activity` | audit history in plain language |
| `/internal/ads/*` | admin-service proxy (read + emergency stop), service credential |

Representative examples:

```http
POST /api/v1/ads/campaigns/7f1c…/plans/3/approve
Authorization: Bearer <creator JWT>
Content-Type: application/json

{ "plan_hash": "sha256:9b2e…", "authority_mode": "APPROVAL" }
```

```json
{
  "success": true,
  "message": "Plan approved",
  "data": {
    "campaign_id": "7f1c…",
    "plan_version": 3,
    "status": "APPROVED",
    "budget": {
      "currency": "INR",
      "authorized_total_minor": 100000,
      "reserve_minor": 5000,
      "allocations": [
        { "platform": "GOOGLE_ADS", "cap_minor": 57000, "platform_budget_type": "TOTAL", "worst_case_exposure_minor": 57000 },
        { "platform": "META_ADS",   "cap_minor": 38000, "platform_budget_type": "LIFETIME", "worst_case_exposure_minor": 38000 }
      ],
      "taxes_included": false
    }
  },
  "errors": [],
  "metadata": null
}
```

```json
{
  "success": false,
  "message": "Allocation exceeds the authorized budget",
  "data": null,
  "errors": [{ "code": "ADS_BUDGET_EXCEEDED", "message": "Requested exposure 1,02,000 exceeds available 95,000 (INR, minor units)" }],
  "metadata": null
}
```

```json
GET /api/v1/ads/campaigns/7f1c…/performance?from=2026-11-01&to=2026-11-07
{
  "success": true, "message": "Success",
  "data": {
    "freshness": { "GOOGLE_ADS": "2026-11-07T09:10:00Z", "META_ADS": "2026-11-07T08:55:00Z" },
    "platforms": [
      { "platform": "GOOGLE_ADS", "spend_minor": 31250, "impressions": 18400, "clicks": 610,
        "conversions": 22.0, "cost_per_conversion_minor": 1420,
        "attribution": { "model": "DATA_DRIVEN", "conversion_actions": ["Lead form submit"], "note": "Conversions may change for up to 15h+" } },
      { "platform": "META_ADS", "spend_minor": 20400, "impressions": 52100, "reach": 30110, "clicks": 840,
        "conversions": 15.0, "cost_per_conversion_minor": 1360,
        "attribution": { "window": "7d_click_1d_view", "result_type": "lead" } }
    ],
    "comparison_caveat": "Platforms count conversions differently; totals are not additive.",
    "confidence": "INSUFFICIENT_DATA"
  },
  "errors": [], "metadata": null
}
```

Proposed new error codes: `ADS_BUDGET_EXCEEDED`, `ADS_POOL_FROZEN`,
`ADS_MODE_DRAFT`, `ADS_APPROVAL_REQUIRED`, `ADS_PLAN_HASH_MISMATCH`,
`ADS_ACCOUNT_NOT_READY`, `ADS_ACCOUNT_LINKED_ELSEWHERE`,
`ADS_CURRENCY_MISMATCH`, `ADS_REAUTH_REQUIRED`, `ADS_PLATFORM_REJECTED`,
`ADS_PLATFORM_UNAVAILABLE`, `ADS_GENERATION_LIMIT`, `ADS_FEATURE_DISABLED`.

## 12. Events (proposed, `ads.*` namespace, all additive)

`ads.connection.connected|revoked`, `ads.campaign.published|partially_published|failed|paused|stopped|completed`,
`ads.budget.authorized|reallocated|frozen`, `ads.decision.proposed|applied|reverted`,
`ads.anomaly.detected`, `ads.connection.reauth_required`. Published via
`ads_outbox` → `ads-event-publisher`. Consumers: notification-service (new
rules: approval needed, anomaly, re-auth, published/failed) and later
analytics-service. Payloads carry IDs, statuses and amounts in minor units —
never tokens, never ad copy, never customer data.

## 13. Security and tenancy notes

- Ownership checks on every query by `owner_user_id` + `advertiser_id`;
  callback state bound to user + advertiser; ad-account linking checks the
  connection belongs to the same advertiser.
- No workspaces exist (`00-current-state.md` §8). Single-owner only until
  auth-service gains the ADR 0008 workspace module; team access to ads is
  **[blocked]** on that.
- `EncryptedString` uses one Fernet key with no versioning
  (`shared-lib/sendlo_shared/security/encryption.py:32-50`). Ads tokens
  should get their own key (`ADS_TOKEN_ENCRYPTION_KEY`), a startup guard
  that rejects dev defaults (the gap F-06 documents for instagram/gmb), and
  a `MultiFernet`-style rotation path — an additive shared-lib change to be
  approved separately.
- `sendlo_shared.logging` has no automatic secret redaction; adapters must
  never log request bodies, URLs with tokens, or raw platform error bodies
  (GMB `safe_error` pattern, `gmb-service/app/models/gmb_post_google_action.py`).
- Global kill switch `ADS_WRITES_ENABLED` (env, default `false`) checked by
  the publish worker before every claim, plus per-advertiser/per-campaign stop.

## 14. Platform adapter contract

```python
class AdPlatformAdapter(Protocol):
    platform: Platform
    # read
    async def list_accessible_accounts(self, conn) -> list[AccountInfo]: ...
    async def check_readiness(self, conn, account) -> Readiness: ...
    async def fetch_resource_state(self, conn, account, refs) -> list[ObservedState]: ...
    async def fetch_performance(self, conn, account, window, cursor) -> PerformancePage: ...
    # write — callable only from ads-publish-worker
    async def validate(self, conn, account, op) -> ValidationResult: ...
    async def execute(self, conn, account, op) -> OperationOutcome: ...  # SUCCEEDED | FAILED(category) | UNKNOWN
    # errors normalized: AUTH, PERMISSION, RATE_LIMITED(retry_after), TRANSIENT, POLICY_REJECTED,
    # VALIDATION, QUOTA_EXHAUSTED, NOT_FOUND, UNKNOWN — raw platform bodies never escape
```

A third platform (e.g. Microsoft Ads, LinkedIn) is a new adapter module
plus a `Platform` enum value — no change to budget, planning or
optimization code (AGENTS.md §4 rule).
