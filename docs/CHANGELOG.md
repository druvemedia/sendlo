# Sendlo Backend — Documentation Changelog

> Tracks what changed **in the backend** and, correspondingly, in the frontend-facing documentation sets
> (`frontend-handbook/`, `frontend-integration/`, and the standalone root-level prompts). Entries are
> ordered newest first. Each entry names the actual backend change, which docs were updated in response,
> and whether it's breaking for an already-in-progress frontend build.

---

## 2026-11-24 — H1: admin hard delete runs the full deletion plan, locks first, deletes the identity last

**Backend change (admin-service, auth-service, gmb-service):**

- **admin-service.** `POST /admin/users/{id}/hard-delete` (`USER_HARD_DELETE`) now runs the self-service
  worker's full plan (`STEP_PLAN` / `DEPENDS_ON`) through one shared module, `app/services/deletion_plan.py`,
  instead of its own 6-step list. Newly run: webhook-service, gmb-service, review-service (stop collection and
  historical retention), usage-service, Razorpay cancellation and analytics-service.
  - New first step `auth-service:deletion-lock`.
  - The identity step runs only when every other step is COMPLETED; otherwise it is `BLOCKED`
    (`error_code: PREREQUISITES_INCOMPLETE`) and the operation ends `PARTIALLY_FAILED`.
  - A successful `POST /operations/{id}/retry` resumes the blocked steps.
  - Concurrent starts for one user return 409.
  - Operations created before this change can't be retried into completion (409); they need a separately
    authorised backfill, which has not been run.
- **auth-service.** New internal route `POST /internal/users/{id}/deletion-lock` (admin-service credential):
  sets the existing `deletion_requested_at` restriction and revokes sessions; idempotent; 409 while a
  self-service request is open. Restore is refused while the lock is set, and a self-service deletion request
  can't be created for a locked account (it could otherwise be cancelled to lift the lock).
- **gmb-service.** `POST /gmb/oauth/connect` returns 403 `ACCOUNT_RESTRICTED` (503 while restriction state is
  unknown) for a restricted account; the callback redirects with `reason=account_restricted` /
  `temporarily_unavailable` before any token exchange. The deletion step's `left_on_google` gains
  `description_fixes`.

**Review fixes (same day, H-1 / H-2 / M-1):**

- **auth-service:** new table `auth.deleted_user_tombstones` (migration `f4b8d2c6a1e9`, additive). The identity
  step writes it in the same transaction, and the restriction snapshot keeps a deleted id for
  `ACCOUNT_DELETION_TOMBSTONE_MINUTES` (default 1440, never below the token lifetime + 5 min), so a pre-lock
  access token can't act for a deleted identity.
- **shared-lib + six gated services (seven since the 2026-11-25 fixes below):** read-only probe `GET /internal/account-restrictions/status`
  (admin-service credential).
- **admin-service:** the hard delete refuses to start or retry unless every gated service reports enforcement
  enabled and ready (409 `RESTRICTION_ENFORCEMENT_INACTIVE` / 503 `RESTRICTION_ENFORCEMENT_UNAVAILABLE`). It
  gains the step `account-restrictions:propagation` after the lock. Retries take a per-operation claim (409
  while another request runs the operation or another operation for the user).
- **gmb-service:** location discovery, location enable, automation settings and consent grants refuse
  restricted accounts (403 `ACCOUNT_RESTRICTED`, 503 when unknown), like OAuth.

**Final-review blockers (same day, H-A / M-A / M-B):**

- **shared-lib:** `AccountRestrictedException` (403 `ACCOUNT_RESTRICTED`) and `require_unrestricted(gate,
  user_id)`, the same fail-closed contract gmb-service already used, for the services below.
- **instagram-service:**
  - `POST /oauth/connect` refuses a restricted account before any state is minted.
  - `GET /oauth/callback` burns the state, then refuses its owner before the code is exchanged, so there's no
    token, no account row, no webhook subscription and no connected event. It redirects with
    `reason=account_restricted` or `temporarily_unavailable`.
  - `POST /accounts/{id}/refresh-profile` and `POST /accounts/{id}/media/sync` are refused too.
  - The token, profile and media-URL refresh workers skip restricted owners, and skip the pass while the state
    is unknown.
- **whatsapp-service:** `POST /whatsapp/accounts/connect` refuses before the credentials are sent to Meta or
  stored, and `POST /whatsapp/conversations/{id}/messages` refuses before anything is queued.
- **automation-, notification- and review-service:** the user routes that create or change records or
  trigger an external action refuse restricted accounts. Reads and cleanup routes don't. Each service's route
  classification is pinned by a contract test.
- **admin-service `account-deletion-worker`:** each pass confirms enforcement in all gated services (six then, seven since 2026-11-25)
  (the same status probe as the hard delete) before it moves an APPROVED request to DELETING or runs any
  cleanup. If that fails, neither runs that pass. The worker records `restriction:<code>` (heartbeat
  error code), raises alert `RESTRICTION_ENFORCEMENT_UNCONFIRMED`, and retries on the next pass.

**Consolidated-review blockers (2026-11-25, H-1 / M-1 / L-1 / M-2):**

- **payment-service becomes the seventh restriction-gated service.**
  - New: the additive migration `b3e7d1c9a4f2` (`payment.account_restriction_snapshot`), the status probe, and
    `get_unrestricted_user_id`.
  - Refused before any Razorpay call or billing write: `POST /checkout/order`, `/checkout/verify`,
    `/payments/{id}/retry`, `/subscription/resume`, `/subscription/manual-renew` and `/subscription/change-plan`.
  - Webhooks never activate a subscription for a restricted owner: an AUTO mandate is cancelled at Razorpay
    (verified) and the row ends CANCELLED, and the payment stays recorded.
  - A late `subscription.activated` never revives a CANCELLED or EXPIRED row.
  - The plan-change sweep creates no new mandate for a restricted owner.
  - admin-service's hard-delete preflight and the deletion worker's preflight now require payment-service as well.
- **gmb-service:** every user route that acts on Google or writes user-owned records refuses restricted accounts,
  including on locations that were already enabled. Stop and cleanup routes stay open. Pinned by a route-inventory
  test.
- **usage-service:** `usage.purged_subjects` (additive migration `c7d2e9f4a1b3`, using the shared
  `sendlo_shared.purged_subjects`). Events consumed after the usage purge create no rows. The purge response gains
  `purged_subject_tombstone_new`.
- **webhook-service (M-2):** design only, `audits/H1_WEBHOOK_EVENT_RETENTION_DESIGN.md`. It needs D1 and a
  retention decision.

**Release-candidate review fixes (2026-11-25, H-1 / M-1 / M-2 / M-3):**

- **payment-service:** an unknown restriction state on one stuck subscription no longer aborts the subscription
  worker's pass. That row is skipped untouched, and period-end cancellation, MANUAL grace and plan-change sweeps
  still run.
- **notification-service:** `notification.purged_subjects` (additive migration `a7c3e9f1d2b5`). After the
  notification purge, the rules engine and the dispatcher create no delivery or in-app row for the user. That
  covers late, retried and DLQ-replayed events, events from later deletion steps, and deliveries already in hand.
  The purge response gains `purged_subject_tombstone_new`.
- **gmb-service:** photo uploads, audits, post series, review sync, reply automation and post publishing now:
  - exclude restricted owners in their selection queries;
  - claim nothing while restriction state is unknown;
  - re-check the owner immediately before each Google or AI call.

  Repository selection methods gain an optional `exclude_location_ids`.
- **Webhook retention design (M-3):** revised for Meta account-id reuse. Nothing is dropped before the retry
  window has passed. It also documents the limit on attributing old events. Still design only; no webhook event is
  pruned.

**Final blocker fixes (2026-11-25, M2-A / M2-B / M3-A):**

- **gmb-service post publishing (M2-A):** stale-claim recovery now:
  - excludes restricted owners in its query, so they never take its oldest-first slots;
  - selects nothing while restriction state is unknown, leaving rows PUBLISHING and untouched.

  Items deferred by the per-item check no longer count as work, so a pass of only deferred items returns 0 and the
  worker sleeps instead of spinning. `GmbPostScheduleRepository.list_stale_publishing` gains an optional
  `exclude_location_ids`.
- **gmb-service automated replies (M2-B):** the final pre-publish recheck reads the owner's restriction after the AI
  generation: before the pre-write Google read and again immediately before the Google write. RESTRICTED or UNKNOWN
  holds the attempt with no Google write, no new attempt and `workflow_status` unchanged. There are two new
  `hold_reason` values, `ACCOUNT_RESTRICTED` and `RESTRICTION_UNKNOWN`; they're additive, since the documented
  contract treats unknown values as a generic hold.
- **Webhook retention design (M3-A):** a purged-account marker now records the deleted identity, and only a mapping
  to a *different* Sendlo identity supersedes it. The deletion's own still-cached mapping (the webhook step runs
  before the Instagram and WhatsApp purges) and stale entries for the old identity are treated as unresolved and
  leave the marker armed. Five worked examples were added, and a new open point covers releasing markers for an
  abandoned deletion. Still design only.

**Docs updated:**
- `admin-frontend-integration/07-account-deletion-review.md`;
- `GMB_FRONTEND_INTEGRATION.md` (OAuth reasons);
- `GMB_AUDIT_ARCHITECTURE.md` §14.5;
- `operations/runbook.md` §5.1 (deployment order with the migration first, worker preflight, *What the
  restriction covers*);
- `audits/ACCOUNT_DELETION_FINAL_AUDIT.md` (H1 note);
- `frontend-integration/02-api-reference.md` (Instagram callback reasons, automation), `11-notification-service.md`,
  `12-whatsapp-service.md`, `13-review-collector.md`, `15-account-deletion.md` §15.7 (all restricted routes);
- `08-payment-service.md`;
- `audits/H1_WEBHOOK_EVENT_RETENTION_DESIGN.md`;
- the runbook's rollout procedure, which adds the hard-delete freeze and rollback.

**Breaking for frontends?** Additive, but these routes can now return 403 `ACCOUNT_RESTRICTED` or 503
`TEMPORARILY_UNAVAILABLE` for an account being deleted:
- GMB location discovery and enable, and automation grants;
- the Instagram, WhatsApp, automation, notification, review, GMB and payment write routes in §15.7.

Normally the app can't call them then (sessions are revoked), but an already-issued token can for up to 15
minutes. The Instagram and GMB callbacks gain two `reason` values; unknown values already fall back to a
generic failure. The admin operation view gains steps, the `BLOCKED` status on manual hard deletes, and new 409
cases. Four additive migrations: auth, payment, usage and notification.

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
