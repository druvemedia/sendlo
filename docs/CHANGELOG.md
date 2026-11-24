# Sendlo Backend — Documentation Changelog

> Tracks what changed **in the backend** and, correspondingly, in the frontend-facing documentation sets
> (`frontend-handbook/`, `frontend-integration/`, and the standalone root-level prompts). Entries are
> ordered newest first. Each entry names the actual backend change, which docs were updated in response,
> and whether it's breaking for an already-in-progress frontend build.

---

## 2026-11-23 — GMB-AUTOFIX-P2: business-description fixes (disabled by default)

**Backend change (gmb-service):**
- Migration `f7c2a9d4e1b6` (parent `e4d1b6c3a5f8`), additive: `gmb_audit_fixes`, `gmb_audit_fix_events`.
- Nine endpoints under `/gmb/actions/{id}/fixes`, `/gmb/fixes/*` and `/gmb/locations/{id}/fix(es|-quota)`.
- New `gmb-fix-worker`. Description-only `locations.patch` (with `validateOnly`) and a fixed-mask read.
- Paid gate on the shared entitlement cache; per-location monthly AI quota; deterministic validator.
- Account-deletion integration (fix tables retained; open fixes cancelled).
- `AI_PROPOSAL` fix mode, only while `GMB_FIX_ENABLED`. **`GMB_FIX_ENABLED=false` by default; no live Google
  call was made in development or tests.**

**Breaking for already-in-progress client builds:** none. All additive. With the flag off, every existing
response is unchanged.

**Docs updated:**
- `GMB_AUDIT_ARCHITECTURE.md` §14.
- `GMB_FRONTEND_INTEGRATION.md` §27.27.
- `operations/configuration-reference.md` (17 settings, `GMB_FIX_ENABLED` flag row).
- `operations/runbook.md` (worker, migration head, health/troubleshooting).
- `architecture/00-current-state.md` (worker table).
- `audits/AI_GMB_AUTOFIX_P2_READINESS.md`.

## 2026-11-23 — GMB-AUTOFIX-P1: Action Center fix guidance; Review Collector no longer recommended

**Backend change (gmb-service):**

- Every Action Center item gains an additive `fix` object (`GMB_FRONTEND_INTEGRATION.md` §27.26).
- An action's `sendlo_action` now reflects the catalogue's current mapping.
- Catalogue `2026.11.1` changes Sendlo-action mapping and review-request wording only:
  - REV_001/003/004/005 no longer point at the Review Collector;
  - REV_001/REV_002 say "each customer" instead of "satisfied/happy customers";
  - gallery photo checks point at the existing photo upload;
  - logo/cover checks point at nothing.
- Stored audit findings and narratives are shown without the Review Collector.
- No migration, no new endpoint, no Google or AI call.

**Breaking for already-in-progress client builds:** none. The new field is additive; the changed values keep their
shape. The shared display-copy file changed, so both repos' SHA-256 pins were updated together.

**Docs updated:**

- `GMB_AUDIT_ARCHITECTURE.md`: §3 header corrected from "120 checks, 2026.10.1" to 135 / `2026.11.1`; Sendlo-action
  column; §12 "Fix guidance".
- `GMB_FRONTEND_INTEGRATION.md`: §27.22, new §27.26.
- `audits/AI_GMB_AUDIT_AUTOFIX_READINESS.md` §0, `audits/AI_GMB_AUTOFIX_P1_REPORT.md`,
  `audits/REVIEW_COLLECTOR_GATING_REMOVAL_PLAN.md`.

## 2026-10-12 — Backend-wide documentation coverage audit (SENDLO-BACKEND-DOC-AUDIT-1)

**Backend change:** none (documentation only), verified at `main` @ `ee0f90d`. Report and coverage
matrix: [`audits/backend-documentation-coverage.md`](audits/backend-documentation-coverage.md).

**Breaking for already-in-progress client builds:** none. No contract changed. Clarifications that client
code should act on:
- iOS push must register the **native APNs token** (`getDevicePushTokenAsync`), not an Expo or
  FCM-on-iOS token (handbook ch15 §15.9).
- Access tokens remain valid until `exp` after logout or revoke-all (ch15 §15.10).
- All rate limits are per client IP; GMB audit limits were wrongly documented as "per user".
- There is no self-service account deletion endpoint (ch15 §15.12, ch18).

**Docs added:** `README.md` (docs entry point), `audits/backend-documentation-coverage.md`,
`operations/configuration-reference.md` (every setting, generated from code),
`operations/runbook.md` (processes, migrations and heads, RabbitMQ topology, health, troubleshooting).

**Docs updated:** handbook `03` (emulator/simulator/device networking), `04` (revocation note), `15`
(§15.9–15.14), `18` (status rows), `23` (+19 GMB routes, 450 total); integration `00` (object storage),
`11` (native push tokens); `GMB_AUDIT_ARCHITECTURE.md` and `GMB_FRONTEND_INTEGRATION.md` (rate-limit
keying); architecture `00`, `04`, `09`, `12`, `README`; root `README.md`; `infra/nginx/README.md`;
`ai-lib/README.md`. Four pre-existing broken anchors fixed: handbook `03` (→ ch04 §4.11) and `04`
(→ ch05 `register/start`), integration `00` (§2.4 storage, ch01 §9 capability gate).

---

## 2026-10-03 — Mobile documentation remediation (Phases A–D)

**Backend change:** none in this pass (documentation only). Verified against `main` @ `9ce9b53`, then
re-checked at `ce3da4a` (2026-10-04). The 7 GMB routes added in between (logo preview, Google
update/unpublish, series-post auto-approval) were folded into the GMB catalog, ch14 and ch23.
Report: [`SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md`](SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md).

**Breaking for already-in-progress client builds:**
- **Production base URL corrected** to `https://api.sendlo.app` (verified live). `api.sendlo.com`, used in
  every earlier revision, does not serve the API.
- **WhatsApp `POST /api/v1/whatsapp/conversations/{id}/messages` changed in `590a39a`** from `200` +
  `ConversationMessageResponse` ("Message sent") to `201` + `QueuedOutboundSendResponse`
  (`{id, conversation_id, status, text_body, created_at}`, "Message queued"). The request body is
  unchanged. Clients must accept both until production runs `590a39a` (on 2026-10-03 it did not: the new
  status route returned `404`).

**Docs added:** `frontend-integration/12-whatsapp-service.md`, `13-review-collector.md`, `14-gmb.md`;
`frontend-handbook/23-endpoint-index.md` (generated from OpenAPI, 431 routes at `ce3da4a`);
`SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md`.

**Docs updated:** handbook `README`, `01`, `03`, `05` (host only), `10`, `15`, `18` (rewritten);
integration `README`, `00`, `01`, `05`, `07` (host only); `GMB_FRONTEND_INTEGRATION.md` (§4 catalog,
§27.16); `FRONTEND_REVIEW_COLLECTOR_AUDIT.md` and `…_IMPLEMENTATION_PLAN.md` (re-baselined);
`architecture/00-current-state.md`, `architecture/06-channel-architecture.md`; `AGENTS.md` §10.

---

## Backend changes 2026-08-03 → 2026-10-02 not previously recorded here (from `git log`)

Reconstructed from commit history and verified against the code at `9ce9b53` where it affects a client
contract. "Client impact" is relative to the docs as they stood on 2026-08-20 (`ecae94a`).

| Dates | Area | Commits (representative) | Client impact |
|---|---|---|---|
| 08-10 | Auth: avatar upload, name edit; Google sign-in for mobile (PKCE `code_verifier`) | `011d6d1`, `f669268` | Additive. Documented in handbook ch4/5/15 |
| 08-11 | Instagram Login migration, one IG account per workspace, media sync | `b3e71c6` | Documented (handbook ch1/5, `INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md`) |
| 08-11 → 08-20 | analytics-service, admin-service, usage-service, follow gate, notification-service | `78abf3e`, `1f7c49c`, `bb7ba32`, `f425fca`…`24bf048`, `81cc8fb`, `5cc87ff`, `836367a` | Additive. Integration ch9–11; admin docs |
| 08-21 → 10-03 | **gmb-service** (OAuth, sync, AI replies, posts, CTA, consent, auto-reply worker, images, scheduling, series, owner services, topic guard, logo processing) | `cb377b9` … `6fa20db`, `6574e89`, `92b8279`, `ce3a459`, `af09170`, `f9a0051`, `a62245e`, `9ce9b53`, `13ea614`, `320e630` | Additive; contract in `GMB_FRONTEND_INTEGRATION.md`; mobile notes in integration ch14 |
| 08-23 → 08-27 | CI gates; Phase 0C resilience + observability (error envelopes now carry `metadata.request_id`) | `07a20a4`, `5fff851`, `ea8a746`, `bf73583` | Additive field on errors. Handbook ch10, integration ch5 |
| 08-28 → 09-03 | **whatsapp-service** Phase 1A–1D (manual connect, inbox, manual reply, WebSocket) | `e8600f9`, `1a1b841`, `c7c6305`, `1537da0` | New. Integration ch12 |
| 09-03 → 09-19 | **review-service** RC-1…RC-10, AI-1, GAP-1…GAP-6, business logo/welcome image, `ai-lib` | `e6a9927` … `a7cda14`, `e429003`, `6124564`, `5993b72`, `41fa626`, `a81fb62`, `cda5d96` | New. Integration ch13; RC specs re-baselined |
| 10-02 | WhatsApp durable queued outbound delivery | `590a39a` | **Breaking** response change on `POST …/messages` (see above); new `GET …/outbound/{id}` |

---

## Unreleased (2026-08-03) — Documentation reconciliation pass

**Backend change:** none — this pass verified that `payment-service` had grown into "Payment Service
2.0" (dual renewal modes, checkout verify/session polling, billing portal, grace periods,
upgrade/downgrade) sometime after the previous documentation pass, and that the frontend-facing docs
had, in the meantime, already been updated to match (found accurate on re-verification against the live
source, file by file).

**Docs added:**
- `backend/docs/PAYMENT_SERVICE_V2_AUDIT.md` — new. Verifies the Payment Service 2.0 implementation
  against each of the 15 previously-requested improvements; identifies remaining gaps (two unverified
  Razorpay webhook event-type strings, no formal `PaymentProvider` interface, no usage-tracking data
  source, unconfirmed pause/resume webhook handling).
- `backend/docs/CHANGELOG.md` — this file.

**Docs updated:**
- `backend/docs/BACKEND_AUDIT_REPORT.md` — added §9 (Payment Service 2.0 dedicated audit summary),
  updated §1's payment-service row, updated §8 with the `GET /plans` breaking-change entry, renumbered
  and expanded the priority-recommendations list (was §9, now §10).
- `backend/docs/FRONTEND_TEAM_KICKOFF_PROMPT.md` — added a second correction notice; updated the Phase
  3a billing description and the "definition of done" checkout-verification bullet to the 2.0 contract.
- `backend/docs/PAYMENT_INTEGRATION_AUDIT_PROMPT.md` — reframed throughout: the "two checkout paths"
  description, the endpoints-to-search-for list, the report template, and the "expected correct state"
  section all now describe the 2.0 contract (in-app widget for both checkout types, `checkout/verify` +
  `checkout/session` polling, `renewal_mode`) instead of the original hosted-redirect model.
- `backend/docs/FULL_INTEGRATION_EXECUTION_PROMPT.md` — section 5 (payment-service integration scope),
  the platform-wiring bullet, the ground-truth note, and the final correctness checklist all updated to
  the 2.0 contract.

**Docs verified unchanged (already accurate, no edit needed):**
- `backend/docs/frontend-integration/08-payment-service.md` — read in full against the real source;
  every endpoint, response shape, TypeScript interface, and Mermaid diagram confirmed accurate.
- `backend/docs/frontend-handbook/05-api-integration-guide.md` (PAYMENT-SERVICE section),
  `09-typescript-models.md` (`types/payment.ts`), `06-screen-flows.md` (§6.17) — all three already
  reflected the 2.0 contract in full; confirmed against the real source, no corrections required.

**Breaking for frontend:** none introduced by this pass (see the "Payment Service 2.0" entry below for
the actual breaking change, which predates this pass).

---

## Payment Service 2.0 (backend change, documented across two passes)

**What changed in the backend** (`payment-service`, versioned in-code as 2.0 / 2.0.1 "Plan
Configurability" / 2.0.2):
- `RenewalMode` (`AUTO`/`MANUAL`) — a subscription's renewal mechanism is now chosen independently of
  its billing cadence (`Plan.billing_interval`). `POST /checkout/order` accepts `renewal_mode` in its
  body; `Plan.allow_auto_subscription`/`allow_manual_payment` gate which modes a given plan permits.
- **Both checkout types now open in the same in-app Checkout.js widget** — the previous
  "subscription checkout redirects to a Razorpay-hosted page" flow is gone; `short_url` is now a
  fallback link only.
- `POST /checkout/verify` (new) — verifies the widget's own client-side callback signature; writes only
  a cosmetic `client_verified_at` marker, never activates anything.
- `GET /checkout/session/{id}` (new) — the endpoint the post-checkout success/failure screen is built
  on; a single `state` enum instead of composing booleans from `GET /subscription`/`GET /payments`.
- `GET /billing/status` (new) — single-call billing-portal entry point; never 404s.
- `GET /plans/current` (new) — the caller's current plan's limits/features in one call.
- `GET /billing/health` (new) — unauthenticated operational diagnostics endpoint (network-gated, not
  app-gated, by convention).
- `POST /subscription/manual-renew` (new) — renews a MANUAL subscription.
- `POST /subscription/change-plan` (new) — upgrade/downgrade, `effective: "immediate" | "next_cycle"`.
- `grace_until` on `Subscription` — a PAST_DUE subscription (either renewal mode) stays entitled until
  this deadline passes, not the instant a charge fails or a period ends.
- `pending_plan_id` on `Subscription` — a scheduled next-cycle plan change.
- Refund (`refund.processed`) and dispute (`payment.dispute.created`) webhook handling added — recording
  only, does not auto-revoke entitlement.
- `Plan` gained `limits`, `features`, `allow_auto_subscription`, `allow_manual_payment`, `customizable`,
  `display` — plan capabilities and presentation metadata are now backend-owned, not hardcoded in the
  frontend.

**Breaking change:** `GET /plans` response shape changed from a bare `Plan[]` array to
`{ features: FeatureCatalogEntry[], plans: CatalogPlanEntry[] }`, with `plans` including two synthesized,
non-purchasable entries (Free, Enterprise — both `id: null`). Any frontend built against the old bare-list
shape breaks on this endpoint specifically; every other addition above is additive.

**Docs affected:** `frontend-integration/08-payment-service.md` (full rewrite, prior pass);
`frontend-handbook/05-api-integration-guide.md`, `06-screen-flows.md` §6.17, `09-typescript-models.md`
(prior pass); all three standalone root prompts (this pass, see above);
`PAYMENT_SERVICE_V2_AUDIT.md` (this pass).

---

## Workflow Builder engine (backend change, documented in a prior pass)

**What changed:** a full multi-step automation engine was added — `Workflow`/`WorkflowStep` (authoring,
automation-service) and `WorkflowVersion`/`WorkflowExecution`/`WorkflowExecutionStep` (execution,
instagram-service), with `StepType` (`SEND_DM`/`PUBLIC_REPLY`/`HIDE_COMMENT`/`WAIT_FOR_MESSAGE`),
inbound-DM/button-tap webhook handling (`InstagramMessageReceivedEvent`/`InstagramPostbackReceivedEvent`),
and three new instagram-service workers. `Automation` gained `instagram_media_id`/`media_scope`
(`ALL_MEDIA`/`SPECIFIC_MEDIA`, server-derived) and `workflow_id`/`workflow_version`.

**Breaking change:** none — all additive. (`media_scope`/`instagram_media_id` directly explain a
previously-reported frontend bug: tapping a media item went to Instagram instead of automation creation,
because no field existed yet to scope an automation to one specific post.)

**Docs affected:** `WORKFLOW_ENGINE_INTEGRATION.md` (new, prior pass); `BACKEND_AUDIT_REPORT.md` §1, §8.

---

## Instagram Login migration + media sync + message templates (backend change, documented in a prior pass)

**What changed:** Instagram Login (Business Login for Instagram) replaced the legacy Facebook Login for
Business flow — no Facebook Page indirection anymore. `InstagramAccountResponse.facebook_page_id` was
removed. Profile-enrichment fields were added. A media-sync feature (`CreatorMedia`, incremental sync
from Meta) and a standalone Message Templates CRUD (automation-service, not capability-gated, not wired
to `Automation`) were added.

**Breaking change:** `InstagramAccountResponse.facebook_page_id` removed.

**Docs affected:** `INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md` (new, prior pass).

---

## Nginx gateway + payment-service discovery (backend change, documented in a prior pass)

**What changed:** an Nginx reverse-proxy gateway (`infra/nginx/`) was found fronting all five services in
production (a `docker-compose.override.yml` restores direct per-service ports for local dev). A full
`payment-service` (Razorpay billing) was found to already exist, contradicting an earlier (incorrect)
statement in `PAYMENT_INTEGRATION_AUDIT_PROMPT.md` that no payment service existed at all.

**Docs affected:** `frontend-integration/00-overview.md` (base-URL/service-table correction, prior pass);
`frontend-integration/08-payment-service.md` (authored, later superseded by the 2.0 rewrite above);
all three standalone root prompts (corrected, prior pass).
