# 13 — Compatibility Rules

## 1. The rules (also in `AGENTS.md`, restated here with the reasoning)

1. **Never remove or change the meaning of an existing API field, status
   code, or endpoint.** Add instead. Every documented endpoint in
   `docs/frontend-integration/`/`docs/admin-frontend-integration/` is
   consumed by real code this repository cannot inspect.
2. **Never change an existing event's meaning or drop a field a consumer
   already reads.** Bump `event_version`, add fields, per
   `04-event-architecture.md` §6.
3. **Never run a destructive migration** — no dropped columns/tables that
   another service or a live client might depend on, no renames without a
   compatibility window.
4. **Never change the JWT shape, the response envelope, or the `/api/v1`
   prefix** without treating it as a platform-wide breaking change.
5. **New capability = new endpoint/event/table/optional field.** Not a
   rewrite of an existing one.
6. **State the compatibility impact before implementing**: what exists
   today, what stays unchanged, what's extended, what's new, what could
   break, whether it's reversible.

## 2. For every major change proposed by this architecture, answered explicitly

| Change | Exists today | Stays unchanged | Extended | New | Could break | Backward-compat mechanism | Rollback |
|---|---|---|---|---|---|---|---|
| Universal Contact | Nothing | All 10 existing services/schemas | Nothing required | `core` schema, Contact/Conversation/Business Object tables | Nothing — Contact Core only consumes existing events, never writes to existing schemas | Additive schema, additive events | Drop the new schema; zero impact on existing services |
| Workspace/tenancy | Nothing | Every existing table's `user_id` scoping | Optional, later: nullable `workspace_id` on specific existing tables, only when a concrete need arises | `workspaces`/`workspace_members` tables | Only if a table were made `workspace_id`-required prematurely — explicitly staged to never happen (`03-data-architecture.md` §4) | Implicit personal workspace backfill; nullable-first columns | Each stage is independently reversible; no stage requires the next |
| Channel Framework | Instagram/GMB bespoke code | Instagram/GMB code and schemas, unchanged | Nothing required immediately | A contract in `shared-lib`; future channels implement it | Nothing — a contract with no implementations changes nothing until a new channel adopts it | N/A — purely additive | Remove the unused contract module |
| Integration Framework | Nothing (Razorpay is bespoke in payment-service) | `payment-service`'s Razorpay code, unchanged | Recommended, not required: extract `PaymentProvider` interface | `integration-service`, new schema | Nothing to `payment-service`; new service is independent | New service, new schema | Stop/remove `integration-service`; `payment-service` unaffected |
| Flow Engine generalization | `automation-service`/`instagram-service`'s existing workflow model | `Automation.message_template`/`link` legacy path; existing `StepType` values become one channel's registered node types | `WorkflowStep.condition`'s reserved field is superseded, not repurposed with assumed semantics | Node registry, branching/loop/delay/subflow/error-branch node types, `flow.*` events | Nothing — existing `workflow.*` events and executions are untouched; new node types are opt-in per flow | Additive node types, additive events, unchanged legacy path | New flows can be disabled without affecting existing automations |
| Observability (tracing/metrics) | No-op placeholders with real call sites | Logging, correlation IDs | `configure_tracing()`/`configure_metrics()` implemented for real | `/metrics` endpoint per service | Nothing — filling in an existing no-op function body | N/A | Feature-flaggable via existing `ENABLE_TRACING`/`ENABLE_METRICS` |

```mermaid
flowchart TB
    subgraph Today["Today"]
        T1["10 services,\nno tenancy,\nno contact,\nno integration framework,\nno branching flows"]
    end
    subgraph Additive["Additive phase (no breaking changes)"]
        A1["New schemas: core, integration"]
        A2["New services: Core Platform, integration-service"]
        A3["New events: contact.*, flow.*, integration.*"]
        A4["New optional columns: workspace_id (nullable)"]
    end
    subgraph Coexist["Coexistence phase"]
        C1["Legacy Automation/Workflow path\nkeeps working unmodified"]
        C2["New Flow Engine node types\nused only by newly-authored flows"]
        C3["Personal workspace = implicit default\nfor every existing user"]
    end
    subgraph LaterOptional["Later, optional, per concrete need"]
        L1["workspace_id required on a\nspecific table, once fully backfilled"]
        L2["A module extracted into its\nown service, once it justifies it"]
    end
    Today --> Additive --> Coexist --> LaterOptional
```

## 3. Concrete drift already found in this repo (why this discipline matters)

These are real examples, found during this audit, of documentation and
code disagreeing — kept here as a caution, not to assign blame:

- **`docs/architecture.md`** describes exactly 6 services and predates
  `admin-service`, `usage-service`, `notification-service`, and
  `gmb-service` entirely. It self-annotates some of its own staleness but
  not the missing services. Treat `00-current-state.md` as authoritative
  instead.
- **`docs/frontend-integration/00-overview.md`** and
  **`07-env-vars-best-practices-checklist.md`** both assert "no MinIO/S3
  object storage exists in this backend." This is false — MinIO is a real,
  running service backing `auth-service`'s avatar uploads, with a working
  Nginx route (`/avatars/`). Whoever next touches those frontend docs
  should correct this; it wasn't corrected as part of this task since
  editing those docs was out of scope for an architecture audit.
- **`gmb-service`'s own code repeatedly cites `docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md`**
  as the source of truth for its compliance policy, phase boundaries, and
  product defaults. **That file does not exist anywhere in the repository
  or git history.** The design rationale it's supposed to contain is
  currently unrecoverable from docs — only from re-reading the code's own
  comments. Worth reconstructing deliberately if gmb-service's Phase 3+
  work (AI reply generation) is ever picked up, rather than assuming the
  cited rationale is available somewhere.
- **`payment-service/RUNBOOK.md` and `app/scripts/seed_plans.py`'s
  docstring** both claim "no plan-authoring API exists on purpose" — but a
  real one (`app/api/v1/internal_plan.py`) was added later by the Admin
  Control Plane project and is actively used by `admin-service`. The code
  is current; those two docs are stale on this specific point.
- **`docs/ADMIN_BACKEND_AUDIT_REPORT.md`** and
  **`docs/admin-frontend-integration/02-rbac-and-permissions.md`** both
  state `subscriptions.write` is SUPER_ADMIN-only; the actual Alembic
  migration (`c3d8f2a591b7`) grants it to `ADMIN` too. Permission-code
  facts should be pulled from migrations directly, not from prose docs, as
  this audit did.

**The pattern in all five examples**: a doc was accurate when written, and
the code moved on without the doc being updated. This is exactly why
`AGENTS.md` §1 requires updating architecture docs in the same change that
changes the architecture — not as a follow-up task.
