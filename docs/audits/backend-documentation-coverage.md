# Backend Documentation Coverage Audit (SENDLO-BACKEND-DOC-AUDIT-1)

**Date:** 2026-10-12 · **Baseline:** `main` @ `ee0f90d` (tracking `origin/main`, working tree clean at start)
**Scope:** documentation only. No application code, schema, migration, CI, Compose, Nginx, `.env` or
`.env.example` file was changed. Nothing was committed.
**Audience:** backend lead, maintainers, DevOps, QA, and the mobile/web client teams.
**Evidence level:** repository source plus locally imported FastAPI apps. **No runtime, staging or
production system was contacted**, and no external API (Google, Meta, Razorpay, AI, SMS, email) was called.
Production statements quoted from earlier docs keep their original dates and were not re-verified.

## 1. Summary

- **Routes:** 461 registered HTTP operations (including 12 `/health`) plus 1 WebSocket across 12 services,
  i.e. **450 total non-health routes: 449 HTTP routes plus 1 WebSocket**. The generated endpoint index
  covered 431 of those 450; the 19 missing ones were all GMB routes added after its `ce3da4a` snapshot.
  **Now 450/450 are indexed and 0 index rows are stale.** Every route is included in the generated
  endpoint index. Creator, web, and admin routes also have feature documentation where applicable.
  Internal service routes are indexed, but some do not have dedicated contract-level documentation.
- **Access model verified end to end:** every `/internal/*` and `/platform-analytics/*` route is
  unreachable through the active Nginx config; every creator-JWT route is reachable; nothing is misrouted.
- **Configuration:** 26 base and 418 service-specific settings enumerated from code. 104 service-specific
  settings are absent from their `.env.example` (81 of them in gmb-service). No configuration is read
  outside `Settings`. All of it is now documented in a generated reference.
- **Workers and events:** 31 deployed workers, 52 registered events, 11 durable consumer queues (one with
  no consumer). The topology is now documented with queue names, DLQs and publishers.
- **Biggest corrections:** `00-current-state.md` (service count, exposure, GMB status, storage,
  integrations), `04-event-architecture.md` (event count and consumer map), the root README (6 of 12
  services, no migration step), the Nginx README (4 of 12 services), `ai-lib/README.md` ("no service
  imports this"), and GMB docs that called IP-keyed rate limits "per user".
- **High-risk unknowns that remain:** production configuration (secrets set? flags?), deployed revision,
  and Google/Meta/APNs/FCM live behaviour. None of these can be verified from the repository. See §5 and §6.

## 2. Service and component inventory

Status key: **Active**, **Active (flag-gated)**, **Partial**, **Deprecated**, **Planned**, **Unverified**.

| Component | Path | Status | Primary documentation |
|---|---|---|---|
| auth-service (35 ops) | `auth-service/` | Active | handbook [04](../frontend-handbook/04-authentication-guide.md), [05](../frontend-handbook/05-api-integration-guide.md), [15](../frontend-handbook/15-mobile-integration.md); integration [01](../frontend-integration/01-authentication.md) |
| instagram-service (15) | `instagram-service/` | Active | handbook 05, integration [02](../frontend-integration/02-api-reference.md), [05-automation-architecture](../architecture/05-automation-architecture.md) |
| automation-service (21) | `automation-service/` | Active | handbook 05, integration 02, [WORKFLOW_ENGINE_INTEGRATION.md](../WORKFLOW_ENGINE_INTEGRATION.md) |
| webhook-service (4) | `webhook-service/` | Active; `POST /webhook/meta` **Deprecated** alias of `POST /webhook` | [00-current-state](../architecture/00-current-state.md), [06-channel](../architecture/06-channel-architecture.md) |
| payment-service (47) | `payment-service/` | Active | integration [08](../frontend-integration/08-payment-service.md), [RUNBOOK](../../payment-service/RUNBOOK.md) |
| analytics-service (17) | `analytics-service/` | Active | integration [09](../frontend-integration/09-analytics-service.md), [SUPER_ADMIN_ANALYTICS.md](../SUPER_ADMIN_ANALYTICS.md) |
| admin-service (112) | `admin-service/` | Active | [admin-frontend-integration/](../admin-frontend-integration/README.md) |
| usage-service (7) | `usage-service/` | Active | integration [10](../frontend-integration/10-usage-service.md) |
| notification-service (37) | `notification-service/` | Active; push delivery **Partial** (no credentials, never exercised end to end) | integration [11](../frontend-integration/11-notification-service.md), [admin 06](../admin-frontend-integration/06-notifications.md) |
| gmb-service (73) | `gmb-service/` | Active (flag-gated: post images, auto-approval, audit schedules, audit performance, Places) | [GMB contract](../GMB_FRONTEND_INTEGRATION.md), integration [14](../frontend-integration/14-gmb.md), [GMB_AUDIT_ARCHITECTURE](../GMB_AUDIT_ARCHITECTURE.md) |
| whatsapp-service (12 + WS) | `whatsapp-service/` | Active, phased (no templates, campaigns, Embedded Signup or contacts: **Planned**, `AGENTS.md` §10) | integration [12](../frontend-integration/12-whatsapp-service.md) |
| review-service (81) | `review-service/` | Active | integration [13](../frontend-integration/13-review-collector.md), [REVIEW_COLLECTOR_RC0_AUDIT.md](../REVIEW_COLLECTOR_RC0_AUDIT.md) |
| shared-lib (`sendlo_shared`) | `shared-lib/` | Active | [00-current-state](../architecture/00-current-state.md), module docstrings |
| ai-lib (`sendlo_ai`) | `ai-lib/` | Active (used by gmb, review) | [`ai-lib/README.md`](../../ai-lib/README.md), [AI_COMMON_ARCHITECTURE_AUDIT.md](../AI_COMMON_ARCHITECTURE_AUDIT.md) |
| 31 workers | `*/app/workers/` | Active | [00-current-state §5](../architecture/00-current-state.md#5-background-workers), [runbook §1](../operations/runbook.md#1-process-inventory-docker-composeyml) |
| Manual tools and scripts (19) | `*/app/workers/rebuild_*`, `*/app/scripts/` | Manual or one-off | [runbook §1](../operations/runbook.md#not-deployed-manual-operational-tools) |
| Nginx | `infra/nginx/` | Active (HTTP block); HTTPS block **commented** and incomplete | [infra/nginx/README.md](../../infra/nginx/README.md), runbook §6.4 |
| Postgres / Redis / RabbitMQ / MinIO | `docker-compose.yml`, `infra/postgres/` | Active | runbook §1–4 |
| CI | `.github/workflows/ci.yml` | Active (tests only, no deploy) | [ci-and-quality-gates.md](../ci-and-quality-gates.md) |
| Metrics / tracing | `shared-lib/sendlo_shared/{metrics,tracing}` | **Planned** (no-op hooks) | [12-observability](../architecture/12-observability.md) |
| Backups | none in repo | **Unverified** (no procedure defined) | runbook §2 |
| Tenancy / workspaces, universal contacts, integration framework | none | **Planned** | architecture 03, 07, 08, 09 and ADRs |

## 3. Method

All scripts ran from a scratch directory outside the repository. None is committed.

1. **Git baseline:** `git status --porcelain` (empty), `git branch -vv` (`main` @ `ee0f90d` → `origin/main`).
2. **Routes:** for each service, a subprocess with a clean environment ran `sys.path.insert(service_dir);
   from app.main import app`. That builds the app without running its lifespan, so nothing connects to a
   database, broker or external API. The script then walked `app.routes`. FastAPI 0.141 wraps included
   routers lazily, so the walk goes through `fastapi.routing._IncludedRouter.effective_candidates()`. The
   missing optional modules `reportlab` and `pywebpush` were stubbed in-process for gmb- and
   notification-service imports; nothing was installed. `app.openapi()` was generated in the same process
   and its operation count matched the registered HTTP operations exactly for all 12 services.
3. **Access class:** derived from the dependencies resolved on each route: `get_current_user_id` /
   `get_current_token` → creator JWT; `get_current_admin_id` / `require_permission` → admin JWT;
   `verify_admin_service_caller` → admin-service credential; `verify_service_caller` → peer-service
   credential; none → public.
4. **Reachability:** each route path was matched against the active Nginx server block (exact `=`
   locations first, then longest prefix), and the upstream compared with the owning service.
5. **Doc coverage:** every path-like string in `docs/**/*.md` was normalised (`{x}`, `:x`, `<x>`, `${x}` →
   placeholder) and matched by path. The endpoint index was matched by (method, path).
6. **Configuration:** class-level `Settings.model_fields` per service (alias, annotation, default). The
   class was never instantiated, and the script ran with a working directory outside the service, so **no
   `.env` file was read**. Names were compared with each tracked `.env.example`. App code was searched for
   `os.environ`/`os.getenv`.
7. **Events:** the classes in `sendlo_shared.event_bus.events` and `EVENT_REGISTRY`; consumer queues and
   routing keys read from each worker's `consume(...)` call; publishers found by searching for each event
   class's constructor.
8. **Migrations:** `revision`/`down_revision` parsed from `*/alembic/versions/*.py` (no database).
9. **Validation:** link and anchor check over every changed document; endpoint index re-diffed against
   code; configuration reference re-diffed against code (see §7).

### Route counts

| Service | HTTP ops | WS | Creator JWT | Public (no auth dep) | Admin JWT | Internal (admin cred) | Internal (peer cred) | `/health` |
|---|---|---|---|---|---|---|---|---|
| admin | 112 | 0 | 1¹ | 5 | 105 | 0 | 0 | 1 |
| analytics | 17 | 0 | 9 | 7² | 0 | 0 | 0 | 1 |
| auth | 35 | 0 | 14 | 10 | 0 | 9 | 1 | 1 |
| automation | 21 | 0 | 16 | 0 | 0 | 4 | 0 | 1 |
| gmb | 73 | 0 | 71 | 1 | 0 | 0 | 0 | 1 |
| instagram | 15 | 0 | 8 | 1 | 0 | 4 | 1 | 1 |
| notification | 37 | 0 | 9 | 0 | 0 | 27 | 0 | 1 |
| payment | 47 | 0 | 16 | 2 | 0 | 27 | 1 | 1 |
| review | 81 | 0 | 42 | 18 | 0 | 18 | 2 | 1 |
| usage | 7 | 0 | 2 | 0 | 0 | 3 | 1 | 1 |
| webhook | 4 | 0 | 0 | 3 | 0 | 0 | 0 | 1 |
| whatsapp | 12 | 1³ | 9 | 0 | 0 | 2 | 0 | 1 |
| **Total** | **461** | **1** | **197** | **47** | **105** | **94** | **6** | **12** |

¹ admin-service's session-bound admin logout (admin token, not a creator token). ² `/platform-analytics/*`:
no auth dependency at all, protected only by having no Nginx location. ³ Authenticated by a single-use
`?ticket=`, not a dependency. **Mobile-safe** = the index's §1: 207 routes (196 creator-JWT HTTP + 10
public auth routes + the WebSocket). **Never from a client app:** 105 admin + 5 admin-auth + 1 admin
logout, 107 internal, 4 webhooks. **Web-only:** the 18 `/r/*` collector routes and 2 OAuth callbacks.

## 4. Coverage matrix

Coverage: **C** complete · **P** partial · **M** missing · **S** stale · **X** conflicting. "After" is the
state once this audit's edits are applied.

| Component / capability | Status | Source of truth | Existing documentation | Before | After | Remaining gap | Verification |
|---|---|---|---|---|---|---|---|
| Endpoint index (all routes) | Active | each `app/api/router.py` | handbook ch23 | P (431/450) | C | Regenerate per router change | Route walk + OpenAPI diff |
| Auth: registration (OTP-first, dual identifier) | Active | `auth-service/app/api/v1/auth.py`, `services/auth_service.py`, `registration_session.py` | handbook 04 §4.2, 05; integration 01 | C | C | — | Source; `tests/test_auth_api.py`, `test_registration_session.py` |
| Auth: email/phone + password login, lockout | Active | `auth_service.login` | handbook 04 §4.3 | C | C | — | Source; `test_auth_service.py` |
| Auth: phone-OTP passwordless login | Not implemented | — | handbook 18 §18.15 | C | C | — | Route walk (no such route) |
| Auth: Google (auth code + PKCE) | Active | `google_oauth_client.py`, `login_with_google` | handbook 04 §4.4, 15 §15.2 | C | C | Redirect URIs live in Google Console (unverifiable) | Source; `test_google_oauth_client.py` |
| Auth: token format and lifetime | Active | `shared-lib/.../security/jwt.py`, base config | handbook 04 §4.1; 00-current-state §8 | C | C | — | Source |
| Auth: refresh rotation and reuse detection | Active | `auth_service.refresh` | handbook 04 §4.7 | C | C | — | Source |
| Auth: revocation semantics (stateless access tokens) | Active | `security/dependencies.py` | — | **M** | C | — | Source (handbook 15 §15.10, 04 §4.9) |
| Auth: sessions, login history | Active | `auth.py` sessions routes | handbook 04 §4.10 | C | C | — | Source |
| Auth: password reset/change, email/phone change | Active | `auth_service` | handbook 04 §4.5–4.6; integration 01 | C | C | — | Source; `test_otp_service.py` |
| Auth: suspension / deletion effects on login | Active | `_reject_if_inactive`, `refresh` | admin docs | P | C | — | Source (handbook 15 §15.10) |
| Auth: self-service account deletion | **Not implemented** | — | — | **M** | C (documented as absent) | Backend/product decision (F-03) | Route walk |
| Auth: rate limits (IP and identifier) | Active | `auth.py`, `otp_service.py` | integration 01 (partial) | P | C | IP spoofability (F-01) | Source (handbook 15 §15.11) |
| Envelope, errors, request id | Active | `shared-lib/.../responses`, `exceptions/handlers.py`, `middleware` | handbook 10, integration 05 | C | C | — | Source |
| Instagram connect, media, automations, workflows, templates | Active | instagram/automation routers | handbook 05, integration 02 | C | C | — | Index diff |
| Payments, checkout, subscriptions, invoices | Active | payment routers | integration 08, RUNBOOK | C | C | — | Index diff |
| Analytics (creator, client events) | Active | analytics routers | integration 09 | C | C | — | Index diff |
| Platform analytics (`/platform-analytics/*`) | Active, internal | `platform_analytics.py` | ch23 §4 | C | C | No auth dependency (F-18) | Route walk + Nginx match |
| Usage | Active | usage routers | integration 10 | C | C | — | Index diff |
| Notifications: prefs, feed, device tokens | Active | notification routers | integration 11 | P | C | Token-type pitfall now documented | Source (`providers/apns.py`, `fcm_android.py`) |
| Push delivery | Partial | providers | integration 11, handbook 18 | C | C | Credentials, real-device test (F-04) | Source |
| GMB core (OAuth, reviews, replies, posts, series, consent, owner services, logo) | Active | gmb routers | GMB contract, integration 14 | C | C | — | Index diff |
| GMB post verification (12I-1) | Active | `posts.py` | GMB contract §27.19 | P (absent from ch23) | C | — | Index diff |
| GMB deep audit, history, PDF | Active | `audits.py` | GMB_AUDIT_ARCHITECTURE §8, contract | P (absent from ch23; "per user" error) | C | — | Source + index diff |
| GMB Action Center, recurring schedules | Active (schedules flag-gated) | `audit_center.py` | GMB_AUDIT_ARCHITECTURE §12 | P (absent from ch23) | C | — | Index diff |
| GMB Places client | Active, off, no caller | `places_client.py` | GMB_AUDIT_ARCHITECTURE §13 | C | C | — | Source |
| WhatsApp inbox, queued sends, realtime WS | Active | whatsapp routers, `realtime.py` | integration 12 | C | C | Production deployment of `590a39a` unverified | Index diff |
| Review Collector console and public flow | Active | review routers | integration 13 | C | C | Mobile scope undecided (product) | Index diff |
| Super Admin | Active | admin routers | admin-frontend-integration | C | C | — | Index diff |
| Internal service contracts (`/internal/*`) | Active | per-service `internal_*.py`; `service_credential.py` | ch23 §4; 09-security | P (index only) | P | No per-route request/response reference beyond OpenAPI | Route walk |
| Database schemas and ownership | Active | models, `init-schemas.sql` | 00-current-state §3 | P (gmb table list stale) | P | gmb table list still predates post/reply/series tables | Source |
| Migrations: process and heads | Active (manual) | `*/alembic/` | payment RUNBOOK only | **M** | C | — | Parsed versions (runbook §2) |
| Backup and recovery | **Unverified** | none | — | M | C (documented as absent) | Define a procedure (ops) | Repo search |
| Workers (31) | Active | `*/app/workers/`, Compose | 00-current-state §5 | C | C | — | Compose + module scan |
| Manual tools and scripts | Manual | `rebuild_*`, `scripts/` | scattered | M | C | — | Module scan |
| RabbitMQ topology (queues, DLQs, ack, retry) | Active | `shared-lib/.../rabbitmq`, consumers | 04-event §1, §7 (mechanics) | P | C | — | Source (runbook §4) |
| Event catalog (52) | Active | `event_bus/events.py` | 04-event §2 | S ("32") | C | — | `EVENT_REGISTRY` |
| Consumer map | Active | consumers | 04-event §3 | S | C | — | Source |
| Unconsumed `gmb_review_discovered_events` queue | Active (no consumer) | `review_sync_worker.py` | — | M | C | Decide: consume, cap or stop declaring (F-10) | Source |
| External integrations | Active | per-service clients | 00-current-state §6 | S (no WhatsApp/AI, GMB "read-only") | C | Live behaviour unverifiable | Source |
| Object storage (MinIO) | Active | 4 bucket settings | 00-current-state §6; integration 00 | X ("avatars only" / "none") | C | — | Config scan |
| Configuration (all variables) | Active | `*/app/core/config.py` | integration 07 (frontend only), ci-and-quality-gates | **M** | C | `.env.example` gaps (F-11) | Class introspection |
| Feature flags | Active | config | GMB docs (partial) | P | C | — | Source |
| Inert flags (`ENABLE_RATE_LIMIT`, …) | Inert | base config | — | M | C | Remove or implement (F-09) | Repo search |
| Secrets fail-safe behaviour | Active | whatsapp validator; signature verifiers | — | M | C | F-06, F-07 | Source |
| Nginx routing | Active | `conf.d/sendlo.conf` | `infra/nginx/README.md` | S (4/12 services) | C | HTTPS block incomplete (F-13) | Config read |
| Health and readiness | Active | `app_factory.py`, Dockerfiles, `health.py` | scattered | P | C | F-08 | Source |
| Request IDs and correlation | Active | middleware, event bus | handbook 10 | P | C | — | Source |
| Rate limiting (all routes) | Active (IP-keyed) | `redis/rate_limit.py` + route deps | per feature doc | X ("per user" in GMB docs) | C | F-01 | Source |
| Deploy order and rollback | Repo-defined only | Compose, RUNBOOK | root README (stale), payment RUNBOOK | P | C | No deploy automation | Source |
| Logging privacy and rotation | Active | GMB logging | 12-observability | C | C | — | Not re-verified |
| Data retention and deletion | Active | review/gmb retention workers; admin purge | 03-data §7, GMB docs, admin docs | P | P | No single cross-service retention matrix | Source |
| CI | Active | `ci.yml` | ci-and-quality-gates | C | C | — | Not re-verified |
| Root README / onboarding | — | — | `README.md` | S | C | — | — |
| Documentation entry point | — | — | none | M | C (`docs/README.md`) | — | Link check |

## 5. Findings

Ranked: **P0** prevents safe integration or risks incorrect behaviour · **P1** materially blocks
implementation or operations · **P2** important, not immediately blocking · **P3** minor. **No
application code was changed for any of these.** Each one that needs a code or config change waits for
approval.

| ID | Pri | Finding | Evidence | Recommended next action |
|---|---|---|---|---|
| F-01 | **P1** | IP-scoped rate limits and recorded client IPs can be influenced by the client. uvicorn runs with `--forwarded-allow-ips=*`, so it takes the left-most `X-Forwarded-For`, and Nginx appends with `$proxy_add_x_forwarded_for`. Affects register/login/OTP/avatar/GMB/review/checkout per-IP limits and the OTP 20-per-day-per-IP cap. Per-identifier limits still hold. | Every `*/Dockerfile` CMD; `infra/nginx/conf.d/sendlo.conf` (shared proxy headers); uvicorn `ProxyHeadersMiddleware` source | Approve a config fix: restrict `--forwarded-allow-ips` to the Nginx address/network, or have the edge Nginx overwrite `X-Forwarded-For` with `$remote_addr`. Verify what the upstream TLS terminator forwards first. |
| F-03 | **P1** (mobile release) | No creator self-service account deletion. Only admin soft-delete and hard-delete exist. Store policies (Apple 5.1.1(v), Google Play) require in-app deletion initiation. | Route walk: no creator `DELETE` on users | Product + backend decision: new endpoint (reuse the admin purge orchestration) or a human-fulfilled request flow. |
| F-04 | **P1** (mobile push) | Push is not live, and iOS uses **direct APNs**, not FCM, with no validation of `credential`. An Expo push token or an FCM-on-iOS token is accepted and fails silently later. Provider paths have never been exercised against real APNs/FCM. | `notification-service/app/providers/apns.py`, `fcm_android.py`, `schemas/device_token.py` | Decide the iOS transport (direct APNs as built, or FCM, which Firebase would suggest). Provision credentials per environment. Consider validating credential shape per platform. Docs now say which token to send. |
| F-06 | **P1** | instagram-service and gmb-service default `TOKEN_ENCRYPTION_KEY` to a literal development key in the repo, with no production guard (whatsapp-service has one). An unset variable silently encrypts OAuth tokens with a public key. | `instagram-service/app/core/config.py`, `gmb-service/app/core/config.py`, `whatsapp-service/app/core/config.py` validator | Confirm the production `.env` files set it (ops check, no code). Then approve porting whatsapp-service's production validator. |
| F-07 | **P1** | Webhook signature verification does not refuse an empty secret. `META_APP_SECRET` (webhook-service) and `RAZORPAY_WEBHOOK_SECRET` (payment-service) default to empty. | `webhook-service/app/services/signature.py`, `payment-service/app/services/signature.py`, configs | Confirm production sets both. Approve a fail-closed startup or verification guard. |
| F-12 | P1 (carried over) | `/api/v1/gmb` keeps Nginx's 30 s `proxy_read_timeout` while synchronous AI chains can run longer, so a `504` can arrive with the work still completing. | `sendlo.conf` (`/api/v1/r` has 90 s, gmb has none) | Unchanged since the 2026-10-03 report. Approve a timeout raise or async generation. |
| F-05 | P2 | auth-service publishes events inside the request. A RabbitMQ outage makes login, registration completion, Google sign-in and password/identifier changes return `500`, and a failed `register/set-password` has already deleted the Redis registration session. | `auth_service.py` (`_publish` after state changes; `registrations.delete` before `UserRegisteredEvent`), `auth-service/app/core/rabbitmq.py` | Consider an outbox (as webhook/payment/review use) or best-effort publish for non-critical events. Docs describe the current behaviour. |
| F-02 | P2 | Access tokens stay valid after logout, revoke-all, password reset or suspension until `exp` (default 15 min). This is by design but was undocumented. | `shared-lib/sendlo_shared/security/dependencies.py` | Documented (handbook 15 §15.10). Decide whether a denylist or shorter TTL is wanted for suspension. |
| F-08 | P2 | `/health` returns HTTP 200 even when `degraded`, and API containers use `curl -f`, so dependency failure never marks a container unhealthy. | `shared-lib/sendlo_shared/app_factory.py`; Dockerfiles | Alert on `data.status`. Changing the status code is a contract change for monitors and needs sign-off. |
| F-09 | P2 | Base flags `ENABLE_RATE_LIMIT`, `RATE_LIMIT_PER_MINUTE`, `ENABLE_REDIS_CACHE`, `ENABLE_ANALYTICS` are never read; `ENABLE_METRICS`/`ENABLE_TRACING` are no-ops. Operators may believe they control behaviour. | Repo-wide search | Documented as inert. Later: remove (with a compatibility note) or implement. |
| F-10 | P2 | `gmb_review_discovered_events` is declared and bound with no consumer and no length or TTL cap, so messages accumulate forever. | `gmb-service/app/workers/review_sync_worker.py` (`_declare_review_discovered_queue`) | Check production queue depth. Approve one of: add `x-max-length`/TTL, stop declaring until a consumer exists, or purge on a schedule. |
| F-11 | P2 | 104 settings missing from `.env.example` (gmb 81 including `MINIO_*`, instagram 17, payment 2, admin/notification/usage/whatsapp 1 each). Root `.env.example` carries unused `DOMAIN`/`NGINX_HTTPS_PORT`. | Configuration reference §6 | Separate change to the examples (CI copies them, so run CI). |
| F-13 | P2 (carried over) | The commented HTTPS server block lacks 10 API locations plus 7 health/docs aliases. | `sendlo.conf` tail | Sync before enabling HTTPS on this Nginx. |
| F-14 | P2 | `/{svc}/openapi.json` and `/docs` are publicly routed and describe internal routes too. They aren't callable, but their shapes are disclosed. | `sendlo.conf` docs locations | Decide whether production should expose Swagger/OpenAPI (restrict by IP or disable). |
| F-18 | P2 | `/api/v1/platform-analytics/*` has no auth dependency; only the absence of a Nginx location protects it. Anything inside the Docker network can read platform revenue and user metrics. | Route walk (`platform_analytics.py`) | Add the peer-service credential dependency (needs approval). Already documented in ch23 §4. |
| F-15 | P3 | gmb-service has no `depends_on: minio` though it uses MinIO for logos and post images. | `docker-compose.yml` | Add the dependency in a future Compose change. |
| F-16 | P3 | `X-Request-ID` is accepted from clients as-is (any length or content) and logged and echoed. | `shared-lib/sendlo_shared/middleware/__init__.py` | Consider validating format and length. |
| F-17 | P3 | `00-current-state.md` §3 gmb table list still predates post/reply/series/audit tables; there is no cross-service retention matrix. | Doc | Next architecture-doc pass. |

### Documentation defects fixed in this audit

| Document | Defect | Fix |
|---|---|---|
| `frontend-handbook/23-endpoint-index.md` | 19 GMB routes missing; header pointed at `ce3da4a` | Rows merged in sort order; counts 188→207 and 431→450; regeneration note for FastAPI lazy routers |
| `architecture/00-current-state.md` | "10 services"; diagram missing whatsapp/review; usage/notification/whatsapp/review called "internal only" though publicly routed; gmb "read-only, AI reply not built"; analytics "27"; MinIO "avatars only"; integrations missing WhatsApp Cloud API and AI providers; no `ai-lib` | Corrected in place, with a dated re-verification note |
| `architecture/04-event-architecture.md`, `architecture/README.md` | "32 events" (registry: 52); consumer map missing whatsapp, `plan.free_changed` on watermark consumer, wrong analytics count | Catalog rows added; consumer map rewritten; link to runbook topology |
| `GMB_AUDIT_ARCHITECTURE.md`, `GMB_FRONTEND_INTEGRATION.md` | Audit create/report limits described as "per user" | Corrected to per client IP |
| `frontend-integration/00-overview.md` | "No MinIO/S3 object storage exists" | Corrected |
| `README.md` (root) | 6 of 12 services; `.env` loop for 5; no migration step | Updated; links to `docs/README.md` |
| `infra/nginx/README.md` | Routing table for 4 services | Rewritten from active config |
| `ai-lib/README.md` | "No service imports this package yet" | Current-state note added |
| `frontend-handbook/03`, `04`, `15`, `18`; `frontend-integration/11` | Missing: emulator networking, revocation semantics, push-token type, IP-scoped `429`, account deletion, outage behaviour, mobile-safe route pointer | Sections added |
| `frontend-handbook/03`, `04`; `frontend-integration/00` | Four pre-existing broken anchors: `#capability-gates` (03 → ch04), `#registration` (04 → ch05), `#25-storage-minios3` and `01-authentication.md#capability-gate` (00) | Retargeted to `#411-capability-gates`, `#post-authregisterstart`, `#24-storage-minios3`, `#9-the-capability-gate` |
| `architecture/09-security-tenancy.md` | No record of the security behaviours verified in this audit | New §2a: verified behaviours and open findings (F-01, F-02, F-03, F-06, F-07, F-14, F-18) |
| `architecture/12-observability.md` | `/health`-always-200, worker heartbeat, inert/no-op flags undocumented | New "Verified 2026-10-12" subsection, linked to the runbook |
| `CHANGELOG.md` | No entry for this audit | New 2026-10-12 entry |
| `docs/README.md` (new) | No documentation entry point | Added: map by question and by reader, plus document-type classification |

### Deferred (deliberately not done)

- `.env.example` files: not edited, because CI copies them (F-11).
- No new OpenAPI file: OpenAPI is generated per service at runtime (`/openapi.json`) and matches the
  code. Writing a hand-maintained one would create a second source of truth.
- Historical audits, plans, checkpoints and prompts were not rewritten. `docs/README.md` classifies them
  as point-in-time evidence.
- Remaining "four services" wording in older handbook chapters (`20-testing-guide.md`, integration 01/02
  health sections) was left alone, as in the previous report: harmless for integration.

## 6. Mobile readiness assessment

| Question | Answer |
|---|---|
| Can a mobile developer integrate **authentication** from the docs alone? | **Yes.** Registration, login, Google + PKCE, refresh rotation and reuse detection, sessions, password and identifier flows, errors and limits are traced to `auth-service` code and tests. This audit added revocation semantics, IP-scoped `429`s and outage behaviour. External prerequisites: the Google OAuth redirect URIs and the HTTPS App/Universal Link (Console and app config, not backend). |
| Are all required mobile API contracts documented? | **Yes for what exists.** All 207 mobile-safe routes are indexed from code, and each family has a feature chapter. Gaps are in the backend, not the docs: account deletion (F-03) and push (F-04). |
| Are native-client constraints and error behaviour clear? | **Yes.** Secure token storage, PKCE, deep links (`sendlo://instagram/callback`, `sendlo://gmb/callback`), WebSocket lifecycle, idempotency keys, `504` read-before-retry, `429` backoff with no `Retry-After`, the native push-token type, and emulator and cleartext networking. |
| Backend capabilities **not** suitable for mobile now | `/api/v1/r/*` (web-only customer flow), `/api/v1/admin/*`, `/api/v1/internal/*`, `/api/v1/platform-analytics/*`, webhooks. Push delivery (no credentials). Review Collector console (mobile scope undecided). WhatsApp connect (pasting a System User token: works, poor UX, sensitive). |
| Partial or disabled functionality | Push delivery (Partial). GMB post images (`GMB_POST_IMAGE_MODE=off` default), series auto-approval, recurring audits, audit Performance, Places (all off by default; production values unverified). AI providers default to deterministic `template`/`none` unless configured. WhatsApp templates, campaigns, Embedded Signup and contacts (Planned). Passwordless login, single-session revoke, account deletion (Not implemented). |
| Store-release blockers outside documentation | F-03 (account deletion), F-04 (push), and verification that production runs the documented WhatsApp contract (`590a39a`, carried over). |

## 7. Verification record

- **Git baseline:** `main` @ `ee0f90d`, `[origin/main]`, `git status --porcelain` empty. A second
  worktree (`gmb-log-privacy` @ `b456975`) exists and was not touched.
- **Commands run (all read-only for the repo, apart from the documentation edits):**
  `git status/branch/log/ls-files`; the route walk + `app.openapi()` per service (12/12 succeeded);
  class-level config introspection (12/12); `.env.example` name diff; `grep` searches for
  `os.getenv`/`os.environ`, flag usage, event constructors, DLQ declarations, rate-limit dependencies,
  bucket policies, `depends_on`, `alembic`; Alembic revision parsing; the Nginx location match; the
  uvicorn `ProxyHeadersMiddleware` source read from the installed package; the documentation link check.
- **Not run:** service test suites (no code changed; documentation-specific tests don't exist in this
  repo), migrations, Docker, any network call.
- **Verified from source:** everything in §2–§5 unless marked otherwise.
- **Verified from tests:** only by reference (test files named in the matrix exist and cover those
  flows). They were not executed in this audit.
- **Verified at runtime:** route registration and OpenAPI generation (in-process import only).
- **Not verified:** production/staging configuration and deployed revision; Google/Meta/Razorpay/APNs/FCM
  behaviour; TLS termination; backup practice; actual RabbitMQ queue depths.
- **Validation results:** see the final report delivered with this change (link check, index diff,
  configuration diff).
