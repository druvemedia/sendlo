# Sendlo Mobile Documentation Remediation Report (Phases A–D)

**Date:** 2026-10-03 (route surface re-verified 2026-10-04) · **Backend baseline:** `main` @ `9ce9b53`,
re-verified at HEAD `ce3da4a`. Between the two, other sessions added 7 GMB creator routes (logo preview,
Google update/unpublish, series-post auto-approval); these are included in the counts below · **Scope:** documentation only. No Python, model, migration, Nginx
or Docker file was modified, and nothing was committed.

**Audience:** backend lead and the mobile/web client team.

## 1. Verdict

**READY WITH DOCUMENTATION GAPS, BLOCKED ON ONE DEPLOY.** The documentation P0s are resolved. A mobile
engineer can now integrate auth, Instagram/automation, billing, analytics, usage, notifications, GMB
and the WhatsApp inbox from the docs alone. Integration is **not** fully ready because of backend and
deployment items that documentation can't fix (§6): production isn't running the documented WhatsApp
send contract yet, GMB AI generation can 504 behind the proxy, and push delivery isn't live.

## 2. How things were verified

- **Routes:** every service's FastAPI app was imported in a throwaway virtualenv (outside the repo), and
  `app.openapi()` was dumped. At `ce3da4a` that gives 431 operations plus 1 WebSocket. They were classified by path
  family and security scheme, then cross-checked against the active Nginx server block: every
  creator/web/admin/webhook route is routed and no internal route is. The generated result is
  [`frontend-handbook/23-endpoint-index.md`](frontend-handbook/23-endpoint-index.md).
- **Schemas, ordering, limits:** read from `app/schemas`, repositories (`order_by`) and
  `app/core/config.py` defaults.
- **Live production probes (read-only, unauthenticated, 2026-10-03):**
  - `https://api.sendlo.app/auth/health` → `200`, `"environment":"production"`.
  - `api.sendlo.com` and `app.sendlo.com` → no response. `app.sendlo.app` and `sendlo.one` → `200`.
  - Unauthenticated `GET /api/v1/auth/me` → `401` envelope with `metadata.request_id`.
  - WhatsApp, GMB and Review routes → `401` (deployed), **except**
    `GET /api/v1/whatsapp/conversations/{id}/outbound/{id}` → `404` (not deployed).
- **Documented paths:** a script extracted every API path mentioned in each new or updated document and
  matched it against the generated route set. The only unmatched strings were app deep links
  (`sendlo://…/callback`), frontend SPA routes, brace-list shorthand, and the RC spec's *proposed* GAP
  paths, which the re-baseline box now explicitly marks as never built.

## 3. Files

**Created (5)**
- `docs/frontend-integration/12-whatsapp-service.md`: full WhatsApp guide.
- `docs/frontend-integration/13-review-collector.md`: Review Collector client contract and scope rule.
- `docs/frontend-integration/14-gmb.md`: GMB mobile integration (deep link, endpoint map, 504 handling).
- `docs/frontend-handbook/23-endpoint-index.md`: generated catalog of all 431 routes + WebSocket.
- `docs/SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md`: this report.

**Updated (22)**
- **Handbook:**
  - `README.md`: scope, TOC, product paragraph.
  - `01-project-overview.md`: scope, routing table, base URL, multipart/pagination/WebSocket rules, services table, §1.7.
  - `03-environment-setup.md`: base URL; storage/WebSocket notes.
  - `05-api-integration-guide.md`: host only.
  - `10-error-handling.md`: `metadata.request_id`, `504`, WhatsApp `502`.
  - `15-mobile-integration.md`: idempotency correction, GMB deep link, WhatsApp socket lifecycle.
  - `18-not-implemented.md`: rewritten with a status matrix.
- **Integration:**
  - `README.md`: scope note and new chapters.
  - `00-overview.md`: base URL, routing note, storage/admin/inbox corrections.
  - `01-authentication.md`: host only.
  - `02-api-reference.md`: multipart note.
  - `03-data-models-and-types.md`: metadata, WebSocket.
  - `04-frontend-architecture.md`: WebSocket wording.
  - `05-errors-realtime-pagination-uploads.md`: errors, uploads, realtime and pagination rewritten.
  - `07-env-vars-best-practices-checklist.md`: host, storage/WebSocket.
- **Contracts:**
  - `GMB_FRONTEND_INTEGRATION.md`: 6 rows added to the §4 catalog, the incorrect "no PATCH/DELETE" note corrected, §27.16 appended.
  - `FRONTEND_REVIEW_COLLECTOR_AUDIT.md` and `FRONTEND_REVIEW_COLLECTOR_IMPLEMENTATION_PLAN.md`: re-baseline box plus inline markers.
- **Architecture and rules:**
  - `architecture/00-current-state.md`: WhatsApp row, tables, workers.
  - `architecture/06-channel-architecture.md`: diagram plus a new §3.1 on queued outbound.
  - `AGENTS.md` §10.
- `CHANGELOG.md`: new entries covering 2026-08-03 → 2026-10-03.

**Not touched:** in-flight work from other sessions. That includes uncommitted `gmb-service` and
`whatsapp-service` code and tests, and GMB commits `13ea614`/`320e630`, which landed during this work.
GMB contract edits were limited to §4 and an appended §27.16, away from that session's §27.10–27.11
edits.

## 4. Findings resolved

| ID | Pri | Finding | Resolution |
|---|---|---|---|
| A1 | P0 | Docs gave `api.sendlo.com` as the production host | **Verified live**; `api.sendlo.app` everywhere (6 files); `app.sendlo.app` for web redirect examples, with "confirm in Google Console" |
| A2 | P0 | Ch18 said no AI/admin/inbox/pagination/realtime/uploads | Rewritten: §18.0 status matrix (Implemented / Partial / Not implemented / Not available to mobile); billing/analytics sections kept |
| B1 | P0 | WhatsApp had no client docs; `POST …/messages` changed 200→201 | Integration ch12, plus CHANGELOG "breaking" entry and a dual-contract handling table |
| B1 | P0 | No guidance for `UNKNOWN` sends | Ch12 "How to handle UNKNOWN": never auto-resend, verify via history, explicit resend with a new key |
| A3 | P1 | "No pagination anywhere" | Ch5 §10: the 10 endpoints with params/defaults/max/order/metadata; also fixed in handbook ch1, ch18, integration ch3 |
| A4 | P1 | "No idempotency keys on any write endpoint" | Handbook ch15 §15.6 table (WhatsApp body key, checkout header, GMB reply, collector terminal steps) |
| A5 | P1/P2 | Architecture/AGENTS said outbound queue not built | Fixed in `AGENTS.md` §10, `00-current-state.md`, `06-channel-architecture.md` (§3.1 lifecycle) |
| B2 | P1 | Review Collector had no current client contract | Integration ch13; owner console = web (mobile scope undecided), `/r/*` = **web only** |
| B3/C | P1 | GMB 504 risk undocumented | Ch14 + GMB §27.16: per-endpoint retry semantics, read-before-retry table, ≥60 s client timeout. The proxy is **not** claimed fixed |
| C | P1 | Handbook ch1/README described a 7-service Instagram-only product | Scope blocks, routing table and services table updated |
| C | P2 | GMB §4 catalog missing consent + owner services; "no PATCH/DELETE" note false | Rows added with verified rate limits; note corrected |
| C | P2 | RC specs at `8af4a0a` | Re-baseline box: GAP-1…8 status as shipped (several paths differ from the proposal), images, `GET /r/{t}/session`, optional `/words` text |
| C | P2 | Deep-link chapter lacked `sendlo://gmb/callback` | Handbook §15.4 table, router branch and handling rules |
| C | P2 | CHANGELOG stopped at 2026-08-03 | Remediation entry + history table built from `git log` |
| C | P3 | Error examples showed `metadata: null` | Handbook ch10 and integration ch5 use the live-captured shape; the unhandled-500 exception is noted |
| B4 | — | No unified endpoint index | Handbook ch23, generated from OpenAPI |

**Correction to the original audit.** The audit said private-feedback text had become optional. That was
wrong. `/r/{token}/words` text became optional (≤5000); `/r/{token}/feedback` still requires text
(≤4000). The docs reflect the code.

## 5. Findings not resolved, and why

| Item | Why it's open |
|---|---|
| Whether production runs `590a39a` | The route probe shows it doesn't; an authenticated check of `POST …/messages` wasn't possible. Backend must deploy (migrations `a2f8c1e6b9d4`, `b7c4a1e8f2d9`, plus `whatsapp-outbound-worker`) and confirm. |
| Exact Google OAuth redirect URIs registered for prod | These live in Google Cloud Console, which can't be checked from the repo. Docs say "confirm." |
| Review Collector on mobile | A product decision. Documented as "backend-capable, scope undecided." |
| Stale docstring in `whatsapp-service/app/api/v1/realtime.py` (says unread count isn't in REST) and in the `whatsapp_outbound_send.py` model ("no worker exists") | Code changes are out of scope. Flagged in ch12. |
| Remaining "four services" wording in older chapters (e.g. `20-testing-guide.md`, `02-api-reference.md` health section, `01-authentication.md` line 16) | Harmless for integration; left to avoid churning unrelated text. |
| Ch13/ch14 list some routes in abbreviated form | Deliberate for readability. Full paths are in ch23. |
| ~~Uncommitted `GET /gmb/locations/{location_id}/logo`~~ | **Resolved 2026-10-04:** committed by another session; now in the GMB §4 catalog, ch14 and ch23. |
| CORS for cross-origin callers (RC GAP-8) | Deployment config, not re-verified. |

## 6. Remaining backend and deployment risks (not fixed by documentation)

1. **WhatsApp contract not deployed** (above). Clients must handle both `200` (legacy) and `201`
   (queued) until it is.
2. **GMB synchronous AI vs proxy timeout.** The 45 s chain runs behind the default 30 s
   `proxy_read_timeout` on `/api/v1/gmb`, so a `504` can arrive while a draft is still being saved. Post
   generation has no lock, so blind retries create duplicate drafts. The fix is an Nginx change (for
   example 90 s, like `/api/v1/r`) or making generation async. Either needs approval.
3. **Production whatsapp-service reports `"environment":"development"`** on `/whatsapp/health`.
   Verify its production config.
4. **gmb-service health reports `"degraded"`** in production (not investigated; outside doc scope).
5. **Push delivery is not live:** no APNs/FCM credentials in any environment (per
   `NOTIFICATION_PLATFORM_FINAL_READINESS_REPORT.md` §5).
6. **WhatsApp connect needs users to paste a Meta System User token.** That works, but it's a poor
   mobile UX and a sensitive credential. Embedded Signup isn't built.
7. **The commented HTTPS block in `sendlo.conf` lacks seven service locations.** It's harmless today,
   because TLS terminates upstream, but anyone who enables it will break routing.

## 7. Endpoint documentation coverage (188 creator-callable routes at `ce3da4a`)

Measured by literal path match after normalizing `/api/v1` and parameter names. "Before" is the
committed docs at `9ce9b53`; "after" is the working tree.

| Doc set | Before | After |
|---|---|---|
| Mobile doc sets (`frontend-handbook/` + `frontend-integration/`), excluding the generated index | **84 / 188** (WhatsApp 0/10, GMB 0/52, Review 0/42) | **166 / 188** (WhatsApp 10/10, GMB 41/52, Review 31/42). The other 22 appear in abbreviated form in ch13/ch14 |
| Including the generated index (ch23) | n/a | **188 / 188** |
| Any client contract doc (adds GMB contract + RC specs) | 163 / 188 (WhatsApp 0/10, GMB 46/52, Review 33/42) | **188 / 188** |

## 8. Readiness scores (same criteria as the audit)

| Dimension | Audit | Now | Basis |
|---|---|---|---|
| Backend implementation | 7.5 | 7.5 | Unchanged; documentation can't move it (§6) |
| API contract documentation | 4 | 8.5 | 188/188 routes documented; generated index; live-verified host. Deductions: abbreviated paths in two chapters, and older chapters still carry some legacy wording |
| Authentication documentation | 8.5 | 9 | Host fixed; request-id and 504 behaviour added |
| Feature documentation | 4 | 8 | WhatsApp/RC/GMB chapters; ch18 now accurate. RC mobile scope is still undecided |
| Error handling documentation | 6 | 8.5 | Live envelope, WhatsApp 404/409/502, UNKNOWN, 504 |
| **Overall mobile integration readiness** | **5** | **7** | Docs are no longer the blocker; the §6 items are |

## 9. Recommended next steps

1. Deploy `590a39a` to production and re-probe the outbound route; then drop the dual-contract note in
   ch12 and the CHANGELOG.
2. Approve one of: raising `proxy_read_timeout` on `/api/v1/gmb`, or moving GMB generation to an async
   job. Then update ch14 and §27.16.
3. Decide Review Collector mobile scope.
4. Fix the two stale WhatsApp docstrings in the next whatsapp-service code change.
5. Regenerate ch23 after any router change (method described in its header).
