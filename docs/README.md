# Sendlo Backend Documentation: Start Here

**Scope:** a map of every maintained document in `docs/`, by question and by reader.
**Last verified:** 2026-10-12 against `main` @ `ee0f90d` (SENDLO-BACKEND-DOC-AUDIT-1). The authentication documents
were verified again on 2026-12-15 against branch `feature/otp-only-auth`.

**Rule of thumb:** code is the source of truth. Where a document and the code disagree, the code wins.
Record the mismatch in [`architecture/13-compatibility-rules.md`](architecture/13-compatibility-rules.md)
or the [coverage audit](audits/backend-documentation-coverage.md). Read [`../AGENTS.md`](../AGENTS.md)
before any architectural change.

## By question

| I need… | Go to |
|---|---|
| What exists today (services, schemas, workers, integrations) | [architecture/00-current-state.md](architecture/00-current-state.md) |
| Where the platform is going | [architecture/01-platform-architecture.md](architecture/01-platform-architecture.md), [architecture/README.md](architecture/README.md), [ADRs](architecture/decisions/README.md) |
| **Every HTTP/WebSocket route**, who may call it, and where it's documented | [frontend-handbook/23-endpoint-index.md](frontend-handbook/23-endpoint-index.md), generated from code (465 routes + 12 `/health`) |
| Response envelope, error codes, pagination, uploads, realtime | [frontend-integration/05-errors-realtime-pagination-uploads.md](frontend-integration/05-errors-realtime-pagination-uploads.md), [frontend-handbook/10-error-handling.md](frontend-handbook/10-error-handling.md) |
| **Authentication** (sign-in by SMS code, registration, recovery, Google, refresh, sessions) | [auth/OTP_ONLY_AUTH_MIGRATION.md](auth/OTP_ONLY_AUTH_MIGRATION.md) (**authoritative**: flows, security, rollout, open tests), [auth/OTP_LIMITS_REVIEW.md](auth/OTP_LIMITS_REVIEW.md) (are the limits right), [auth/UNIFIED_AUTH.md](auth/UNIFIED_AUTH.md) (one entry for signing in and signing up), [frontend-handbook/04-authentication-guide.md](frontend-handbook/04-authentication-guide.md) (flows), [frontend-integration/01-authentication.md](frontend-integration/01-authentication.md) (contracts and errors), [frontend-handbook/05-api-integration-guide.md](frontend-handbook/05-api-integration-guide.md) (request/response bodies) |
| **Mobile (Expo / React Native)** integration | [frontend-handbook/15-mobile-integration.md](frontend-handbook/15-mobile-integration.md), [frontend-handbook/03-environment-setup.md](frontend-handbook/03-environment-setup.md) |
| Web frontend integration | [frontend-handbook/README.md](frontend-handbook/README.md), [frontend-integration/README.md](frontend-integration/README.md), [frontend-handbook/16-web-integration.md](frontend-handbook/16-web-integration.md) |
| What's implemented, partial or missing (feature status) | [frontend-handbook/18-not-implemented.md](frontend-handbook/18-not-implemented.md) |
| Per-feature client contracts | Payments [08](frontend-integration/08-payment-service.md) · Analytics [09](frontend-integration/09-analytics-service.md) · Usage [10](frontend-integration/10-usage-service.md) · Notifications [11](frontend-integration/11-notification-service.md) · WhatsApp [12](frontend-integration/12-whatsapp-service.md) · Review Collector [13](frontend-integration/13-review-collector.md) · GMB [14](frontend-integration/14-gmb.md), [GMB contract](GMB_FRONTEND_INTEGRATION.md), [GMB audit](GMB_AUDIT_ARCHITECTURE.md) |
| Super Admin console contract (admin JWT, RBAC) | [admin-frontend-integration/README.md](admin-frontend-integration/README.md) |
| **Internal service-to-service contracts** (`/internal/*`, service credential) | [Endpoint index §4](frontend-handbook/23-endpoint-index.md#4-internal-endpoints), [architecture/09-security-tenancy.md](architecture/09-security-tenancy.md), [`shared-lib/sendlo_shared/security/service_credential.py`](../shared-lib/sendlo_shared/security/service_credential.py) |
| Database, schemas and migrations | [architecture/00-current-state.md §3](architecture/00-current-state.md#3-database), [architecture/03-data-architecture.md](architecture/03-data-architecture.md), [operations/runbook.md §2](operations/runbook.md#2-database-and-migrations) (heads, procedure) |
| **Workers, queues, events** | [operations/runbook.md §1 and §4](operations/runbook.md#4-rabbitmq-topology) (processes, queues, DLQs, publishers), [architecture/04-event-architecture.md](architecture/04-event-architecture.md) (catalog, versioning) |
| External integrations and webhooks | [architecture/00-current-state.md §6](architecture/00-current-state.md#6-external-integrations), [architecture/07-integration-architecture.md](architecture/07-integration-architecture.md), [payment-service/RUNBOOK.md](../payment-service/RUNBOOK.md) |
| **Configuration and feature flags** | [operations/configuration-reference.md](operations/configuration-reference.md): every variable per service, generated from code |
| Deployment, rollback, health, troubleshooting | [operations/runbook.md](operations/runbook.md), [infra/nginx/README.md](../infra/nginx/README.md), [payment-service/RUNBOOK.md](../payment-service/RUNBOOK.md) |
| CI and test gates | [ci-and-quality-gates.md](ci-and-quality-gates.md) |
| Security, tenancy, secrets | [architecture/09-security-tenancy.md](architecture/09-security-tenancy.md), [operations/configuration-reference.md §5](operations/configuration-reference.md#5-secrets-names-handling-and-fail-safe-behaviour) |
| Logging, observability | [architecture/12-observability.md](architecture/12-observability.md), [operations/runbook.md §5–6](operations/runbook.md#5-health-signals) |
| **Known gaps, open findings, roadmap** | [audits/backend-documentation-coverage.md §5](audits/backend-documentation-coverage.md#5-findings), [frontend-handbook/18-not-implemented.md](frontend-handbook/18-not-implemented.md), [architecture/00-current-state.md §10](architecture/00-current-state.md#10-known-risks-and-gaps-from-this-audit), [architecture/14-future-extension-guide.md](architecture/14-future-extension-guide.md) |
| What changed and when | [CHANGELOG.md](CHANGELOG.md) |

## By reader

- **Mobile developer (Expo):** [handbook README](frontend-handbook/README.md), then ch [3](frontend-handbook/03-environment-setup.md), [4](frontend-handbook/04-authentication-guide.md), [15](frontend-handbook/15-mobile-integration.md), [18](frontend-handbook/18-not-implemented.md), [23 §1](frontend-handbook/23-endpoint-index.md#1-creator-endpoints-mobile-and-web).
- **Web developer:** [handbook README](frontend-handbook/README.md) and [integration README](frontend-integration/README.md).
- **Backend maintainer:** [`../AGENTS.md`](../AGENTS.md), [architecture/README.md](architecture/README.md), [00-current-state](architecture/00-current-state.md), [coverage audit](audits/backend-documentation-coverage.md).
- **DevOps:** [operations/runbook.md](operations/runbook.md), [operations/configuration-reference.md](operations/configuration-reference.md), [infra/nginx/README.md](../infra/nginx/README.md), [ci-and-quality-gates.md](ci-and-quality-gates.md).
- **QA:** [endpoint index](frontend-handbook/23-endpoint-index.md), [handbook ch20 testing guide](frontend-handbook/20-testing-guide.md), [ch22 integration checklist](frontend-handbook/22-integration-checklist.md), and each service's `tests/`.

## Document types in this folder

| Kind | Examples | How to treat it |
|---|---|---|
| Maintained reference | `auth/`, `architecture/`, `frontend-handbook/`, `frontend-integration/`, `admin-frontend-integration/`, `operations/`, `GMB_FRONTEND_INTEGRATION.md`, `GMB_AUDIT_ARCHITECTURE.md` | Current; update with the code change |
| Generated snapshot | `frontend-handbook/23-endpoint-index.md`, `operations/configuration-reference.md` §8 | Regenerate after router/config changes (method in [audit §3](audits/backend-documentation-coverage.md#3-method)) |
| Point-in-time audits, plans, checkpoints, prompts | `*_AUDIT*.md`, `*_PLAN.md`, `*_CHECKPOINT.md`, `*_PROMPT*.md`, `SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md`, `audits/` | Historical evidence as of their date. Not a contract |
| Historical | `architecture.md`, `docs.zip` (repo root) | Superseded; do not rely on |

**Historical documents that describe password sign-in.** Passwords were removed on 2026-12-15, so ignore what these say
about login, password reset or a password confirmation. They are kept unchanged as evidence: `BACKEND_AUDIT_REPORT.md`,
`ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`, `SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`,
`NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md`, `FRONTEND_REVIEW_COLLECTOR_AUDIT.md`, and in `audits/` the
`ACCOUNT_DELETION_*` files and `backend-documentation-coverage.md`.
