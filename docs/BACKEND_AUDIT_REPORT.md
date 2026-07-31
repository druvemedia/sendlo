# Sendlo Backend — Architecture Audit

> Produced while reading the complete backend source (all five services + `shared-lib`) end to end for
> the frontend integration handbook. This is a **code-grounded audit**, not a generic best-practices
> checklist — every finding below cites the actual file/behavior it's based on. Findings are ordered
> roughly by how much they should influence near-term engineering decisions, not by file location.

---

## Executive summary

The backend is unusually well-documented **in its own source** — nearly every non-obvious decision has
an inline rationale, and several real production incidents are referenced by name (a Redis TTL that
caused silent webhook failures, a regex ReDoS that froze a worker, a race condition in the wait-step
concurrency guard). The two largest external-facing gaps are: (1) a fully-built **workflow engine** with
no frontend-facing documentation existed until this pass, and (2) a real **reliability asymmetry**
between the legacy DM-delivery path (retries with backoff) and the new workflow engine (no retry at
all on step failure) — see §5.

---

## 1. Missing documentation

| Gap | Status |
|---|---|
| Entire workflow-builder engine (7 real endpoints, 5 DB tables across 2 services, 3 background workers, inbound-DM/postback webhook handling) had no frontend documentation | **Fixed this pass** — see `WORKFLOW_ENGINE_INTEGRATION.md` |
| `payment-service` (Razorpay billing, 9 endpoints) had no frontend documentation | **Fixed in a prior pass** — see `frontend-handbook/05-api-integration-guide.md` |
| Instagram Login migration (replacing Facebook Login for Business) and the new media-sync/profile-enrichment features had no updated documentation | **Fixed in a prior pass** — see `INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md` |
| No creator-facing read API for `instagram.workflow_executions`/`workflow_execution_steps` (execution history/status) | **Still open** — see `WORKFLOW_ENGINE_INTEGRATION.md` §11. A creator cannot see "did my workflow actually run" anywhere in the product today. |
| No creator-facing read API for `instagram.message_deliveries` (legacy DM delivery log) | **Still open** — same class of gap, pre-dates the workflow engine. |
| `Nginx` gateway (`infra/nginx/`) existed with no corresponding update to the frontend base-URL guidance | **Fixed in a prior pass** |

## 2. Inconsistent naming / structural drift

- **`facebook_page_id` → `instagram_user_id` rename** (instagram-service's `InstagramAccount`,
  webhook-service's `Event`) was executed cleanly and consistently across both services and the shared
  Redis cache key derivation — no stale references found. Good migration hygiene, flagged here only
  because it's a **breaking contract change** any frontend build must account for (see the dedicated
  update doc).
- **Two independent `TemplateRenderer` implementations existed before this workflow-engine pass** —
  automation-service had its own (`app/services/template_renderer.py`, 5 hardcoded tokens including
  `creator_name`) while the workflow engine introduced a second, shared one
  (`sendlo_shared.templates.TemplateRenderer`, driven by `WORKFLOW_SUPPORTED_VARIABLES`, only 4 tokens —
  no `creator_name`). **Current state**: automation-service's legacy `AutomationService` now imports
  `sendlo_shared.templates.TemplateRenderer` too (confirmed in `automation_service.py`'s current
  imports), so the local `app/services/template_renderer.py` file appears to be **fully superseded** —
  see §4 (dead code) below. The two renderers also support a **different variable set**
  (`creator_name` in the old one, not in the shared one) — worth confirming this wasn't a silent
  capability regression for any automation still relying on `{{creator_name}}` in a legacy
  `message_template` before removing the old file.
- **`MessageTemplateType` enum (`DM`/`PUBLIC_REPLY`/`GENERIC`)** mirrors `StepType`'s vocabulary
  (`SEND_DM`/`PUBLIC_REPLY`) closely enough to invite confusion — a `MessageTemplate` with
  `type: "DM"` has no structural relationship to a workflow's `SEND_DM` step (there is no
  `template_id` reference anywhere), despite the naming overlap. Consider either wiring them together
  or renaming one vocabulary to reduce the appearance of a connection that doesn't exist yet.

## 3. Duplicate logic (real maintenance risk, not just naming)

**Button/config validation constants are defined independently in two services and can drift:**

| Constant | automation-service (`app/services/workflow_validation.py`) | instagram-service (`app/services/executors/send_dm_executor.py`) |
|---|---|---|
| `MAX_BUTTONS` | `3` | `3` |
| `ALLOWED_BUTTON_TYPES` | `{"web_url", "postback"}` | `{"web_url", "postback"}` |

Both are correct *today*, but they are two separate hardcoded copies with no shared source, unlike
`WORKFLOW_SUPPORTED_VARIABLES` (which correctly lives once in `shared-lib` and is imported by both
sides specifically to prevent this exact kind of drift — automation-service's own migration script
comment says so explicitly). If Meta's button limit ever changes, this requires finding and updating
two separate files instead of one; a future edit to only one side would silently produce a workflow
that publishes successfully (automation-service's check passes) but fails at execution time
(instagram-service's check rejects it), or vice versa. **Recommendation**: move `MAX_BUTTONS`/
`ALLOWED_BUTTON_TYPES`/`MAX_BUTTON_TITLE_LENGTH` into `shared-lib` alongside
`WORKFLOW_SUPPORTED_VARIABLES`, following the pattern the codebase already established for exactly this
problem.

**No duplicate endpoints or duplicate persisted models found** beyond the above — the rest of the
codebase consistently follows a "define once in shared-lib, import everywhere" pattern for anything
that must agree cross-service (see `StepType`, `InteractionType`, `WORKFLOW_SUPPORTED_VARIABLES`,
`TemplateRenderer`, every domain event).

## 4. Dead / reserved / not-yet-wired code

None of the following are bugs — each is either explicitly documented as forward-looking or superseded
by a newer implementation. Listed because a future engineer (or an audit like this one) should be able
to find them without re-deriving the same conclusion from scratch.

| Item | Status |
|---|---|
| `automation-service/app/services/template_renderer.py` | Appears superseded by `sendlo_shared.templates.TemplateRenderer` (see §2) — confirm no remaining import, then remove. |
| `WorkflowStepInput.condition` field | Accepted by the publish/analyze API, persisted (`workflow_steps.condition`, `workflow_execution_steps` copies it), **never read or evaluated by any code path**. Purely reserved for a future conditional/branching engine. Flagged in the new frontend doc so consumers don't build a conditional-branching UI assuming it works. |
| `LinkClickedEvent` (shared-lib) | Defined, registered in `EVENT_REGISTRY`, never published by anything. Reserved for a future click-tracking feature. |
| `sendlo_shared.capabilities.ACCOUNT_INCOMPLETE` constant | Defined, no call site. Reserved for a future "bulk capability summary" endpoint. |
| `auth.sessions.device_trusted` column | Exists, defaults `false`, no endpoint ever sets it `true`. Reserved for a future "remember this device" feature. |
| `MessageTemplate` CRUD (automation-service) | Fully built, tested, and API-complete — but has **zero integration** with `Automation` (no `template_id` field exists anywhere). A shipped, working feature that is currently disconnected from the product's core flow. Not "dead" (it's reachable and functional), but worth flagging as incomplete-feature debt if not on a near-term roadmap to actually wire up. |
| `UserRegisteredEvent`, `UserLoggedInEvent`, `AuthSecurityEvent` (auth-service) | Published on every occurrence, consumed by nothing. Explicitly documented in-code as "define the shape now, let a future consumer subscribe later" — not a bug, but three real events with zero current subscribers is worth knowing about before assuming any auditing/notification behavior exists. |
| `POST /webhook/meta` (webhook-service) | Explicitly `deprecated=True`, delegates to the canonical `POST /webhook`. Correctly marked; no action needed, just confirming it wasn't missed. |

## 5. Reliability asymmetry — workflow engine has no retry policy

The **legacy** single-message DM path (`instagram-service`'s `DeliveryManager`/`dm_delivery_worker`) has
a real retry policy: up to `delivery_max_attempts` (default 8) with capped exponential backoff, and
distinguishes permanent failure (`DeliveryIneligible`, `AccountUnavailable`) from transient
(`MetaRateLimited`, generic `ExternalServiceException`) to decide whether to retry at all.

The **workflow engine**'s `WorkflowEngine._fail_step` has **no retry policy whatsoever** — any exception
from any executor (`SendDMExecutor`, `PublicReplyExecutor`, `HideCommentExecutor`) fails the step and
the entire execution **immediately and permanently**, with `WorkflowStepFailedEvent.will_retry`
hardcoded to `false`. This is explicitly called out as a known scope limitation in the engine's own
module docstring ("Retry policy is explicitly future work, not part of this milestone") — not an
oversight, but a real product-facing gap: a transient Meta rate-limit or network blip during a
multi-step workflow now **permanently kills the whole workflow run** for that fan, where the exact same
transient failure in the legacy single-DM path would have quietly retried and succeeded. Given the
workflow engine is the newer, more strategically important path, this asymmetry is worth prioritizing
before it's relied on for anything business-critical.

## 6. Performance / latency characteristics worth knowing about

- **One step per poll pass, by design.** `workflow_worker` advances each `WorkflowExecution` by exactly
  one step per poll cycle (default `workflow_poll_interval_seconds=2.0`, only when idle). A workflow with
  N sequential non-waiting steps takes on the order of N × (poll interval, when the worker isn't already
  busy) to fully complete — a 3-step workflow (e.g. `SEND_DM` → `PUBLIC_REPLY` → `HIDE_COMMENT`) will not
  feel instantaneous even though no step itself waits. This is a deliberate simplicity tradeoff
  (documented in `workflow_engine.py`'s own docstring, "no internal looping — that's `workflow_worker`'s
  job"), not a bug, but product/UX expectations for "how fast does my automation run" should account for
  it, especially if the frontend ever builds a "live status" view against the currently-nonexistent
  execution-history endpoint (§1).
- **Regex matching spawns a full OS process per attempt** (`automation-service`'s `AutomationMatcher`,
  deliberately, to survive catastrophic backtracking — confirmed empirically in the code's own comments
  that a thread-based timeout could not actually bound a GIL-holding runaway regex). This is the right
  tradeoff for correctness/safety, but means every `REGEX`-type automation match costs meaningfully more
  than a `CONTAINS`/`EXACT` match (documented as "several hundred ms" of pure process-spawn overhead on
  Windows' spawn method; comfortably lower on Linux/Docker production's fork method). Worth monitoring if
  REGEX automations become common at high comment volume.
- **`GET /automation` and `GET /message-templates` remain unpaginated**, same as before this pass — no
  new pagination need introduced by the workflow engine itself (workflows are fetched one-per-automation,
  not listed in bulk), but worth re-confirming this doesn't become a problem if a creator ends up with
  hundreds of `SPECIFIC_MEDIA` automations across a large media library.

## 7. Security observations

- **No credential or injection vulnerabilities found.** SQLAlchemy ORM is used consistently (no raw SQL
  string interpolation anywhere read); Argon2 password hashing; Fernet-encrypted access tokens at rest;
  constant-time signature comparison for both Meta and Razorpay webhooks; JWT refresh rotation with
  reuse detection and session-wide revocation on detected reuse.
- **Webhook request logging may be over-broad.** `webhook-service`'s `POST /webhook` route
  (`app/api/v1/webhook.py`) logs the **full raw request body and every request header** at `INFO` level
  on every single Meta webhook delivery (`"webhook.request_received"`), including comment text and DM
  message text verbatim, before any parsing/redaction. This was clearly added deliberately for
  debugging the Instagram Login migration (verifying real payload shapes), but as a standing practice it
  means every fan's comment/DM content flows into application logs at `INFO` (not `DEBUG`) level
  indefinitely. If logs are shipped to a third-party aggregator or retained long-term, this is worth a
  deliberate decision (downgrade to `DEBUG`, or drop the raw-body/headers fields) rather than leaving it
  as a debugging leftover.
- **Dev-only secrets are clearly labeled but should be checklist items before production.**
  `TOKEN_ENCRYPTION_KEY`'s example default (`ELUxNYuFVg71P_NnwR0MifjvubYQyKJhJPCUmEeoNag=`) is a real,
  valid Fernet key committed in multiple `.env.example` files — already commented as "PUBLIC dev-only
  key, generate a real one per environment," which is the correct practice, but worth a hard gate (CI
  check or deploy-time assertion) that no environment ever runs with this literal value, since a
  copy-pasted `.env` is an easy way for this to slip into a real deployment unnoticed.
- **`RAZORPAY_KEY_ID` correctly distinguished from `RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET`** —
  the non-secret key id is safe in frontend bundles (documented as such), the two real secrets never
  appear outside `payment-service`'s own backend config. No issue found.

## 8. Frontend-breaking changes (full detail in the dedicated update docs)

- `InstagramAccountResponse.facebook_page_id` removed (Instagram Login migration).
- `Automation` gained `instagram_media_id`/`media_scope` (additive, non-breaking) and
  `workflow_id`/`workflow_version` (additive, non-breaking, read-only from the frontend's perspective).
- `AutomationMatcher`'s comment-matching now also considers `media_id` — behaviorally invisible to the
  frontend (backend-internal), but explains why a `SPECIFIC_MEDIA` automation only fires on its own post.

See `INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md` and `WORKFLOW_ENGINE_INTEGRATION.md` for the complete,
endpoint-level detail behind each of these.

## 9. Priority recommendations, ranked

1. **Decide the retry policy for workflow step failures** (§5) before the workflow engine carries
   meaningful production traffic — this is the single highest-impact reliability gap found.
2. **Consolidate the duplicated button-validation constants** into `shared-lib` (§3) — low effort, real
   drift risk otherwise.
3. **Confirm `{{creator_name}}` isn't silently lost** for any legacy automation depending on it, before
   removing the superseded local `TemplateRenderer` (§2/§4).
4. **Decide whether `MessageTemplate` gets wired to `Automation`** or is intentionally staying a
   standalone library — currently ambiguous from the code alone (§4).
5. **Reconsider the webhook full-body/header INFO-level logging** (§7) as a deliberate, not incidental,
   choice.
6. **Add a creator-facing execution-history read endpoint** (§1/§6) — the data already exists and is
   fully tracked; only the read API is missing, making this comparatively cheap to close relative to its
   product value (a "did this automation actually send?" screen is a natural, expected feature for this
   product category).
