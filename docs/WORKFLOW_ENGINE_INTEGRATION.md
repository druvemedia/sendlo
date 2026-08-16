# Workflow Engine — Frontend Integration Guide

> **This entire feature was undocumented until this pass.** A full multi-step "workflow builder" engine
> exists in production across `automation-service` (authoring) and `instagram-service` (execution) —
> real API routes, real database models, real background workers, all currently live. Nothing in this
> document is speculative; every endpoint/field/enum below is read directly from the current backend
> source. If your team has any existing frontend work assuming automations are single-message-only,
> that assumption is now outdated — read this whole document before touching the automation UI.
>
> **This also corrects earlier guidance in this project**: a prior answer in this session said
> automations have no way to be scoped to a specific Instagram post. That is no longer true — see
> §3 (`instagram_media_id` / `media_scope`), added alongside this workflow engine.

---

## 1. What this is

An automation can now be more than "comment matches keyword → send one DM." It can run a **published
workflow**: an ordered sequence of steps — send a DM (optionally with buttons), post a public reply,
hide the triggering comment, or **pause and wait for the fan to reply or tap a button** before
continuing. This is what a Manychat/Sendwo-style "flow builder" needs, and it is fully wired end to end,
including inbound-DM/button-tap webhook handling.

**The legacy single-message path still exists and is unaffected.** An automation with no workflow
attached behaves exactly as documented in the existing handbook — `message_template`/`link` fire a
single DM as before. Workflows are strictly additive.

## 2. Architecture

```mermaid
flowchart LR
    subgraph automation-service["automation-service (definition / authoring)"]
        A[Automation] -->|workflow_id, workflow_version| W[Workflow v1, v2, ...]
        W --> WS[WorkflowStep rows]
    end

    W -->|WorkflowPublishedEvent, RabbitMQ| WDC[workflow_definition_consumer]

    subgraph instagram-service["instagram-service (execution)"]
        WDC --> WV[WorkflowVersion replica]
        AMC[automation_matched_consumer] -->|reads| WV
        AMC --> WE[WorkflowExecution + WorkflowExecutionStep rows]
        WEng[workflow_worker: WorkflowEngine.advance] --> WE
        WEng -->|SEND_DM / PUBLIC_REPLY / HIDE_COMMENT| Meta[Instagram Graph API]
        WIC[workflow_interaction_consumer] -->|resumes WAIT_FOR_MESSAGE| WE
    end

    Meta -->|inbound DM / button tap webhook| WH[webhook-service] -->|InstagramMessageReceivedEvent /\nInstagramPostbackReceivedEvent| WIC
```

- **automation-service owns *intent*** — what a workflow *should* do. Publishing creates an immutable,
  versioned `Workflow` + `WorkflowStep` rows and fires `WorkflowPublishedEvent`.
- **instagram-service owns *execution*** — it never queries automation-service synchronously. It
  materializes published versions into its own `workflow_versions` table (via
  `workflow_definition_consumer`), then executes them (`workflow_worker`, one step per poll pass) when a
  comment match arrives with a `workflow_id` attached.
- **Editing a workflow never breaks an in-flight execution** — every edit creates a **new version**
  (never mutates an existing one); an execution that started on v1 keeps running against its own
  immutable snapshot even after the creator publishes v2.
- **A workflow can pause.** `WAIT_FOR_MESSAGE` doesn't send anything — it waits for a real inbound DM or
  button tap from that specific fan (or times out) before the workflow continues.

## 3. `Automation` model additions — media scoping

Two new fields on `Automation`/`AutomationCreateRequest`/`AutomationUpdateRequest`/`AutomationResponse`:

```ts
type MediaScope = "ALL_MEDIA" | "SPECIFIC_MEDIA";

interface Automation {
  // ...all previously-documented fields, unchanged...
  instagram_media_id: string | null;   // CreatorMedia.platform_media_id — the SAME value you already
                                         // have from GET /accounts/{id}/media, not a new lookup
  media_scope: MediaScope;              // server-derived, see below — never send this field yourself
}
```

**`media_scope` is never a request field — it's derived automatically** from whether
`instagram_media_id` was provided:
- Create/update **with** `instagram_media_id` → automation becomes `SPECIFIC_MEDIA`, watching comments
  only on that one post.
- Create/update **without** it (or explicitly `null` on update) → `ALL_MEDIA`, watching comments on
  every post on the account (today's original, only-ever behavior).

```ts
// POST /automation — creating a post-specific automation
{
  instagram_account_id: "…",
  keyword: "link",
  message_template: "Here you go! {{link}}",
  instagram_media_id: "17912345678901234",   // from CreatorMedia.platform_media_id
  // media_scope is NOT sent — the backend sets it to SPECIFIC_MEDIA because instagram_media_id is present
}
```

**This directly answers "why does tapping a media item go to Instagram instead of automation
creation."** The correct UX is now: tapping a media card's dedicated **"Create Automation"** action (not
its `permalink` link, which should stay a separate "View on Instagram" affordance) should navigate to
the automation-create form **pre-filled with `instagram_media_id` set from that card**, so the resulting
rule is genuinely scoped to that post. `GET /automation/media-status` (below) is the bulk endpoint for
showing "this post already has a rule" badges across a whole media grid.

### `GET /automation/media-status`

| | |
|---|---|
| **Purpose** | Bulk lookup: which of a set of media IDs already have a `SPECIFIC_MEDIA` automation attached |
| **Auth + capability** | Required |
| **Params (query)** | `instagram_media_id` — repeatable, e.g. `?instagram_media_id=A&instagram_media_id=B` |

**Success (200)**: `Record<string, Automation>` — a map keyed by `instagram_media_id`, containing only
the ids that actually have one. Call this **once per media gallery page** (all visible ids in one call),
not once per card — it exists specifically to avoid an N+1 pattern.

### `GET /automation?instagram_media_id=...`

`GET /automation` (list) now also accepts an optional `instagram_media_id` query filter — pass it to
show only the automation(s) scoped to one specific post (e.g. an "automations for this post" panel on a
media detail screen).

---

## 4. Workflow authoring API (automation-service)

All under the existing `/automation` prefix, same capability gate as the 5 CRUD endpoints
(`/automation/*` requires email/phone verified, credential, Instagram connected).

### `POST /automation/{automation_id}/workflow`

| | |
|---|---|
| **Purpose** | Publish a new workflow version for an automation — creates it, activates it, archives the prior version if any |
| **Auth + capability** | Required |
| **Params (path)** | `automation_id: string (UUID)` |
| **Body** | `{ steps: WorkflowStepInput[] }` — at least 1 step |

```ts
interface WorkflowStepInput {
  step_order: number;             // ≥0, must be unique within this publish call
  step_type: "SEND_DM" | "PUBLIC_REPLY" | "HIDE_COMMENT" | "WAIT_FOR_MESSAGE";
  is_active?: boolean;            // default true — false preserves the step's config but skips it at runtime
  config: Record<string, unknown>; // shape depends on step_type — see §5
  condition?: Record<string, unknown> | null; // reserved, not currently interpreted by the engine — see §9
}
```

**Success (201)**:
```ts
interface Workflow {
  id: string;
  automation_id: string;
  version: number;                // 1, 2, 3, ... — increments every publish
  status: "ACTIVE" | "ARCHIVED";  // always "ACTIVE" on the response you just published
  created_at: string;
  steps: WorkflowStepResponse[];
}
interface WorkflowStepResponse {
  id: string;
  step_order: number;
  step_type: string;
  is_active: boolean;
  config: Record<string, unknown>;
  condition: Record<string, unknown> | null;
}
```

**Errors**: `404` automation not found/not owned; `422 "Workflow validation failed"` with `errors[]`
containing one entry per problem across every step (not fail-fast) — see §6 for exactly what's checked.
`409`/rate-limit: none specific to this endpoint beyond the standard capability `403`s. **Two plan-limit
`403`s, distinct from the capability gate's own `403`s**: `workflow_steps` (this publish's `steps.length`
exceeds the plan's per-workflow step cap — checked on every publish, draft or active) and
`active_workflows` (only when `steps` would give this automation its **first** active workflow — a
republish of an automation that already has an active workflow never re-checks this one). Both use the
same non-standard error body shape as every other plan-limit rejection — see
[`docs/frontend-integration/10-usage-service.md`](frontend-integration/10-usage-service.md) — **not**
the capability-gate error codes from [§01 §9](frontend-integration/01-authentication.md#9-the-capability-gate);
branch on `errors[0].message === "limit_exceeded"` to tell the two 403 kinds apart.

**Frontend rule**: always call `POST /automation/workflow/analyze` (§7) with the same step list
**before** this endpoint, so validation errors surface in the builder UI pre-publish, not as a raw
422 on save. This endpoint re-runs the identical validation regardless — analyze is a preview, not a
substitute for server-side enforcement.

**Cache strategy**: invalidate the automation's `GET /automation/{id}/workflow` query and (if you show
`workflow_id`/`workflow_version` on the automation card) `qk.automation(id)`.

### `GET /automation/{automation_id}/workflow`

| | |
|---|---|
| **Purpose** | Fetch the currently ACTIVE workflow version + its steps |
| **Auth + capability** | Required |

**Success (200)**: `Workflow` (same shape as publish). **Errors**: `404` — either the automation itself
isn't found/owned, **or** it has no published workflow yet (`WorkflowNotFound`, message: `"This
automation has no published workflow"`) — **both are plain 404s with no distinguishing code**; treat
any 404 here as "show the empty workflow-builder state; the automation still works via its legacy
`message_template` until a workflow is published."

---

## 5. Step types and their `config` shapes

`config` is stored as freeform JSONB, but each `step_type` has a real, enforced shape — send exactly
this, no more, no less.

### `SEND_DM`

```ts
interface SendDmStepConfig {
  message_template: string;        // required — supports {{username}} {{keyword}} {{comment}} {{link}}
  link?: string;                    // optional — fills {{link}}; NOT the button URL, see buttons below
  buttons?: WorkflowButton[];        // optional, max 3
}
interface WorkflowButton {
  type: "web_url" | "postback";
  title: string;                     // required, ≤20 chars, must be unique among this step's buttons
  url?: string;                      // required for type "web_url" — MUST start with "https://"
  payload?: string;                  // required for type "postback" — must be unique among this step's buttons; this exact string comes back in the InstagramPostbackReceivedEvent when tapped
}
```
Sends a DM. If this step runs **before** any real reply has ever come from the fan on this execution,
it uses Meta's Private Reply transport (valid up to 7 days after the triggering comment); once a real
conversation has opened (i.e. this workflow already resumed once from a `WAIT_FOR_MESSAGE`), it
automatically switches to the regular Send API instead — **entirely backend-decided, nothing for the
frontend to configure.**

> **Not previously documented anywhere: the fan may see more text than `message_template` alone.**
> Every DM sent through this step (and the legacy comment→DM path, and every `FOLLOW_GATE` prompt/retry
> message) has the sending creator's plan watermark appended/prepended server-side —
> `Plan.features.branding.watermark` (see [Chapter 8](frontend-integration/08-payment-service.md)). Free
> tier defaults to appending `"Powered by Sendlo"` as a footer. **Build the message-template preview to
> reflect this** (e.g. a faint "+ your plan's watermark" note under the preview) rather than showing only
> the literal `message_template` as what the fan will receive — otherwise a creator's actual delivered
> message will visibly differ from what your preview promised. Does **not** apply to `PUBLIC_REPLY`.

### `PUBLIC_REPLY`

```ts
interface PublicReplyStepConfig {
  message_template: string;   // required, ≤2200 chars — same placeholder tokens as SEND_DM
}
```
Posts a public reply visible under the original post (distinct from a DM). No buttons (Meta doesn't
support interactive buttons on public comment replies).

### `HIDE_COMMENT`

```ts
interface HideCommentStepConfig {}
```
No configuration at all — hides the triggering comment. The config object may be sent empty (`{}`).

### `WAIT_FOR_MESSAGE`

```ts
interface WaitForMessageStepConfig {
  interaction_types?: ("MESSAGE" | "POSTBACK")[];  // default ["MESSAGE"] if omitted — which inbound signal(s) resume this step
  timeout_hours?: number;                            // default 24, must be > 0 if provided
}
```
Pauses the workflow. Resumes the moment a matching inbound DM (`MESSAGE`) or button tap (`POSTBACK`,
matched against a `payload` from a prior `SEND_DM` step's button) arrives from that same fan, or fails
the step once `timeout_hours` elapses with nothing received.

**Only one `WAIT_FOR_MESSAGE` execution is allowed at a time per (Instagram account, recipient)** — if
the same fan re-triggers a workflow that would reach another wait while already waiting on one, the
second execution is silently **skipped** (not failed, not queued) server-side. There is nothing for the
frontend to configure about this; it's automatic conflict prevention.

### `FOLLOW_GATE` — a plan-gated feature, not an environment flag

> **Read this before building any UI for this step type.** `FOLLOW_GATE` ("Follow to Get Link") is real
> code, not a stub. As of Payment Service 2.0.2 it is **no longer controlled by a deployment-wide env
> var** — availability is a per-plan entitlement, exactly like every other capability in `Plan.features`.
> A creator can only publish a workflow containing a `FOLLOW_GATE` step if their current plan has
> `features.workflow.follow_gate: true` (`GET /plans/current` — see the `PlanFeatures` interface above);
> the backend independently enforces this at both publish time (`POST .../workflow`) and at execution
> time on every single run (so a downgrade blocks the *next* attempt immediately, with no redeploy) —
> never rely on the frontend alone to hide the option. Show/hide the "Require a follow" step option in
> the builder UI based on the creator's own `features.workflow.follow_gate` value, the same way you'd
> gate any other plan-limited capability. Independent of entitlement, its real-world reliability is
> **explicitly unconfirmed** — see the caveat below — so don't promise creators a guarantee regardless of
> which plan they're on.

```ts
interface FollowGateStepConfig {
  confirm_message_template: string;      // required — the initial "click below to get access" DM body
  confirm_button_text?: string;          // optional, max 20 chars, default "Confirm" — the Confirm button's LABEL only
  prompt_message_template: string;       // required — the real "please follow to continue" DM (Visit Profile/I'm Following)
  retry_message_template: string;        // required — sent if a later verification attempt finds the user still not following
  unavailable_message_template: string;  // required — sent if verification can't be confirmed at all (see caveat)
  max_retries?: number;                  // 1-10, default 5 (instagram-service's FOLLOW_GATE_DEFAULT_MAX_RETRIES)
  timeout_hours?: number;                // must be > 0, default 24
}
```
`confirm_message_template` (the DM body) and `confirm_button_text` (the button's visible label) are
deliberately separate fields — never encode the label inside the message text. `confirm_button_text` is
purely cosmetic: the button's actual identity at runtime is a fixed, backend-generated postback payload
the frontend never sets and never needs to know — relabelling the button (e.g. "Get Access", "Continue")
cannot change what tapping it does. Same length/non-blank validation as every other button title in this
document (`MAX_BUTTON_TITLE_LENGTH` = 20).

All four message templates support the same placeholder tokens as `SEND_DM`, **plus one additional
token specific to this step**: `{{creator_username}}` (the connected account's own username, for
"follow @creator_username to continue" copy) — not part of the shared `WORKFLOW_SUPPORTED_VARIABLES`
list used elsewhere, so don't offer it in the placeholder helper for any other step type.

**Runtime behavior — two phases, both owned entirely by this one step** (a creator does NOT chain a
separate `SEND_DM` step in front of `FOLLOW_GATE` to get an initial CTA message — a step completes
unconditionally and instantly, so nothing would pause between it and the gate; this exact mistake was
the root cause of an earlier "two messages sent back-to-back" bug):

1. Reaching the step sends `confirm_message_template` with a single "Confirm" button (backend-generated
   payload, not creator-configurable), then pauses.
2. Tapping Confirm triggers a real, live check against Meta's Instagram User Profile API
   (`is_user_follow_business`). **Already following** → the gate is skipped entirely; the workflow
   proceeds straight to the next step. **Not following** → *now, and only now*, `prompt_message_template`
   is sent with the fixed two-button pair ("Visit Profile" / "I'm Following," both backend-generated),
   and the step stays paused.
3. Tapping "I'm Following" triggers another real, live check the same way. Confirmed following → the
   workflow proceeds. Still not following → `retry_message_template` is sent (up to `max_retries` total
   verification attempts, counted across both phases) with the same two buttons; if any check's result is
   ambiguous/unrecognized, `unavailable_message_template` is sent instead — **an ambiguous result is
   never treated as "following," on either phase.** `timeout_hours` with no resolution fails the step.

Every confirm/prompt/retry send is itself a real DM — it consumes `monthly_dm`/`monthly_messages`
plan-usage quota exactly like a `SEND_DM` step (see [Chapter 10](frontend-integration/10-usage-service.md)),
and every verification check (Confirm-triggered or "I'm Following"-triggered) is separately rate-limited
(10 verification attempts/hour per recipient, 500/hour per connected account — distinct from Meta's own
send rate limits).

**The unconfirmed reliability caveat** (`instagram-service/app/services/follow_verification.py`'s own
module docstring, quoted near-verbatim because it matters): Meta's follow-status field is real and
gated behind Meta's own "user consent" precondition — the Instagram user must have messaged the
business or clicked an icebreaker/persistent-menu/button interaction first. **What is NOT confirmed is
whether Sendlo's own interaction pattern (Private Reply → user taps a Button Template postback) actually
satisfies that precondition**, versus Meta requiring a literal typed message instead. This can only be
resolved by empirical staging validation against a real Meta test account, watching specifically for how
often verification comes back ambiguous. Until that validation has happened and been confirmed by
backend, treat this feature as **beta** in any product copy, and do not promise creators a reliable
"gate content behind a follow" guarantee.

**`Automation.follow_gate_enabled`** (`GET`/`POST`/`PATCH /automation` responses) is a **read-only,
derived** boolean — `true` iff the automation's currently-published workflow has an active `FOLLOW_GATE`
step. It cannot be set directly via `AutomationCreateRequest`/`AutomationUpdateRequest`; it only changes
by publishing (or republishing without) a `FOLLOW_GATE` step via `POST .../workflow`. Useful for a list
badge ("Follow-gated") but not something a create/edit form should expose as a toggle. This is
deliberately a *separate* signal from plan entitlement above — `follow_gate_enabled: true` on an
automation whose creator has since downgraded away from a follow_gate-entitled plan is not a bug and not
cleaned up automatically; the automation's config is left alone, execution is simply blocked live until
they're entitled again (upgrade, or an admin re-enabling the feature on their plan).

## 6. Validation rules enforced at publish time (`POST .../workflow` and `POST /workflow/analyze`)

| Rule | Applies to | Error |
|---|---|---|
| At least 1 step | whole workflow | `"A workflow must have at least one step"` |
| Unique `step_order` values | whole workflow | `"Step orders must be unique within a workflow"` |
| `message_template` required | `SEND_DM`, `PUBLIC_REPLY` | `"message_template is required"` |
| `message_template` ≤ 2200 chars | `PUBLIC_REPLY` only | `"Must be at most 2200 characters"` |
| ≤ 3 buttons | `SEND_DM` | `"Maximum 3 buttons allowed"` |
| Button titles unique within the step | `SEND_DM` | `"Button titles must be unique"` |
| Postback payloads unique within the step | `SEND_DM` | `"Postback payloads must be unique"` |
| Button `type` must be `web_url`/`postback` | `SEND_DM` | `"Unsupported button type: ..."` |
| Button `title` required, ≤20 chars | `SEND_DM` | `"Every button requires a title"` / `"...at most 20 characters"` |
| `web_url` button needs an `https://` URL | `SEND_DM` | `"web_url buttons require an https:// URL"` |
| `postback` button needs a `payload` | `SEND_DM` | `"postback buttons require a payload"` |
| `interaction_types` non-empty if provided, values must be valid | `WAIT_FOR_MESSAGE` | `"interaction_types must not be empty"` / `"Invalid interaction type(s): ..."` |
| `timeout_hours` > 0 if provided | `WAIT_FOR_MESSAGE` | `"timeout_hours must be greater than 0"` |

Every `errors[]` entry has the shape `{ step: number | null, field: string, message: string }` — map
`step` back to the step's `step_order` in your builder UI to highlight exactly which step card has the
problem.

### Non-blocking lint warnings (`POST /workflow/analyze` only — never blocks publish)

| Pattern | Warning |
|---|---|
| Workflow's last active step is `WAIT_FOR_MESSAGE` | "Workflow ends on WAIT_FOR_MESSAGE — if it resumes (or times out), nothing further happens." |
| Two consecutive `SEND_DM` steps | "Two consecutive SEND_DM steps — consider merging them into one message." |
| `PUBLIC_REPLY` after a `SEND_DM` | "PUBLIC_REPLY runs after a SEND_DM step — the public reply will post after the DM has already been sent." |
| `WAIT_FOR_MESSAGE` with `timeout_hours > 72` | "WAIT_FOR_MESSAGE timeout is {N}h — fans may lose context by the time it resumes." |
| `HIDE_COMMENT` after a `WAIT_FOR_MESSAGE` | "HIDE_COMMENT runs after WAIT_FOR_MESSAGE — the comment stays visible for as long as the wait takes." |

Show these as dismissible warning badges in the builder, distinct visually from the hard `errors[]` —
a workflow with only warnings is still publishable.

## 7. Builder-support endpoints (automation-service — no persistence, pure reads/computation)

### `GET /automation/builder/options`

Call once when the builder screen mounts; cache aggressively (this is static metadata, not per-user
data).

```ts
interface BuilderOptions {
  step_types: string[];              // ["SEND_DM","PUBLIC_REPLY","HIDE_COMMENT","WAIT_FOR_MESSAGE","FOLLOW_GATE"]
  match_types: string[];             // ["EXACT","CONTAINS","STARTS_WITH","ENDS_WITH","REGEX","ANY_COMMENT"] — same as automation match types.
                                      // ANY_COMMENT matches every valid comment unconditionally and needs no keyword — see
                                      // frontend-integration/03-data-models-and-types.md#any_comment--match-every-comment-no-keyword-required
  button_types: string[];            // ["postback","web_url"]
  interaction_types: string[];       // ["MESSAGE","POSTBACK"]
  supported_variables: string[];     // ["comment","keyword","link","username"] — the {{token}} allowlist
  limits: {
    max_buttons: number;             // 3
    max_button_title_length: number; // 20
    max_public_reply_length: number; // 2200
  };
}
```
**Never hardcode these values client-side** — read them from this endpoint so a future backend limit
change doesn't require a frontend redeploy to match.

### `POST /automation/workflow/analyze`

| | |
|---|---|
| **Purpose** | Validate + lint a draft workflow **without publishing it** — the builder's live "preview" check |
| **Body** | `{ steps: WorkflowStepInput[] }` — same shape as publish, can be empty/incomplete while the creator is still editing |

**Success (200)** — always 200, never errors on an invalid draft (that's the point):
```ts
interface WorkflowAnalyzeResult {
  valid: boolean;
  errors: Array<{ step: number | null; field: string; message: string }>;
  warnings: Array<{ step: number | null; message: string }>;
  estimated_execution: {
    step_count: number;       // active step count
    contains_wait: boolean;   // true if any active step is WAIT_FOR_MESSAGE
  };
}
```
Debounce calls to this while the creator edits (e.g. 300–500ms after the last change) rather than
calling on every keystroke.

A `SEND_DM`/`PUBLIC_REPLY` step whose config carries `template_id` is resolved against the creator's
own `MessageTemplate` library as part of this call (same resolution `POST /{automation_id}/workflow`
does at publish time), so `errors[]` also surfaces template problems with `field: "template_id"`:
template not found / not yours, or the template uses a variable outside `supported_variables` (e.g.
`{{creator_name}}` — valid on a template generally, not inside a workflow step). This is why analyze
is the right place to validate a template pick before the creator commits to publishing.

### `POST /automation/test`

| | |
|---|---|
| **Purpose** | Dry-run simulate a synthetic comment against the creator's real automations/workflows — no Redis cooldown/trigger-counter writes, no real Meta call, nothing sent |
| **Body** | `{ instagram_account_id: string, comment_text: string, commenter_username?: string, media_id?: string }` |

**Success (200)**:
```ts
interface AutomationTestResult {
  matched: boolean;
  automation_id: string | null;
  workflow_id: string | null;
  workflow_version?: number;
  note?: string;              // e.g. "This automation has no published workflow yet — nothing would run."
  steps: Array<{
    step_order: number;
    step_type: string;
    rendered_message?: string;         // SEND_DM / PUBLIC_REPLY — placeholders already substituted
    buttons?: WorkflowButton[];        // SEND_DM only, if configured
    note?: string;                     // WAIT_FOR_MESSAGE / HIDE_COMMENT — human-readable description
    timeout_hours?: number;            // WAIT_FOR_MESSAGE only
    interaction_types?: string[];      // WAIT_FOR_MESSAGE only
  }>;
}
```
This is the **only** way a creator can preview what a workflow will actually say before it goes live —
build a prominent "Test this automation" panel using it, showing each step in sequence with its
rendered message, exactly like a chat preview.

---

## 8. TypeScript — full addition set

```ts
// types/workflow.ts
export type StepType = "SEND_DM" | "PUBLIC_REPLY" | "HIDE_COMMENT" | "WAIT_FOR_MESSAGE";
export type InteractionType = "MESSAGE" | "POSTBACK";
export type WorkflowStatus = "ACTIVE" | "ARCHIVED";

export interface WorkflowButton {
  type: "web_url" | "postback";
  title: string;
  url?: string;
  payload?: string;
}
// Exactly one of `message_template` / `template_id` should be sent per step:
//   - Custom message: set `message_template` (as before), omit `template_id`.
//   - Use existing template: set `template_id` to a `MessageTemplate.id` the
//     creator owns, omit `message_template` (the backend materializes it).
// A `template_id` step is resolved server-side at analyze/publish time — the
// response/GET-workflow shape always includes BOTH keys once resolved:
// `message_template` becomes the resolved snapshot (safe to show read-only
// or in a "preview" pane) and `template_id` is preserved so the builder can
// re-select the right template + mode when a saved workflow is reloaded for
// editing. `buttons`/`link` are independent of which mode was used — a
// template has no buttons of its own, so the step's own button editor keeps
// working exactly the same in both modes.
export interface SendDmStepConfig {
  message_template?: string;
  template_id?: string;
  link?: string;
  buttons?: WorkflowButton[];
}
export interface PublicReplyStepConfig { message_template?: string; template_id?: string; }
export interface HideCommentStepConfig {}
export interface WaitForMessageStepConfig { interaction_types?: InteractionType[]; timeout_hours?: number; }
export type StepConfig = SendDmStepConfig | PublicReplyStepConfig | HideCommentStepConfig | WaitForMessageStepConfig;

export interface WorkflowStepInput {
  step_order: number;
  step_type: StepType;
  is_active?: boolean;
  config: StepConfig;
  condition?: Record<string, unknown> | null;
}
export interface WorkflowStepResponse {
  id: string; step_order: number; step_type: StepType; is_active: boolean;
  config: StepConfig; condition: Record<string, unknown> | null;
}
export interface Workflow {
  id: string; automation_id: string; version: number; status: WorkflowStatus;
  created_at: string; steps: WorkflowStepResponse[];
}
export interface WorkflowPublishInput { steps: WorkflowStepInput[]; }

export interface BuilderOptions {
  step_types: StepType[]; match_types: string[]; button_types: string[]; interaction_types: InteractionType[];
  supported_variables: string[];
  limits: { max_buttons: number; max_button_title_length: number; max_public_reply_length: number };
}
export interface WorkflowAnalyzeError { step: number | null; field: string; message: string; }
export interface WorkflowAnalyzeWarning { step: number | null; message: string; }
export interface WorkflowAnalyzeResult {
  valid: boolean; errors: WorkflowAnalyzeError[]; warnings: WorkflowAnalyzeWarning[];
  estimated_execution: { step_count: number; contains_wait: boolean };
}
export interface AutomationTestInput {
  instagram_account_id: string; comment_text: string; commenter_username?: string; media_id?: string;
}
export interface AutomationTestStepResult {
  step_order: number; step_type: StepType;
  rendered_message?: string; buttons?: WorkflowButton[]; note?: string;
  timeout_hours?: number; interaction_types?: InteractionType[];
}
export interface AutomationTestResult {
  matched: boolean; automation_id: string | null; workflow_id: string | null; workflow_version?: number;
  note?: string; steps: AutomationTestStepResult[];
}
```

```ts
// Additions to the existing Automation / AutomationCreateInput / AutomationUpdateInput (types/automation.ts)
export type MediaScope = "ALL_MEDIA" | "SPECIFIC_MEDIA";

// Automation gains:
//   instagram_media_id: string | null;
//   media_scope: MediaScope;   // read-only, server-derived — never in a request body

// AutomationCreateInput / AutomationUpdateInput gain:
//   instagram_media_id?: string | null;  // presence => SPECIFIC_MEDIA; omit/null => ALL_MEDIA
```

## 9. React Query hooks

```ts
const qkWorkflow = {
  builderOptions: ["automation", "builder-options"] as const,
  workflow: (automationId: string) => ["automation", "workflow", automationId] as const,
  mediaStatus: (mediaIds: string[]) => ["automation", "media-status", ...mediaIds.sort()] as const,
};

function useBuilderOptions() {
  return useQuery({ queryKey: qkWorkflow.builderOptions, queryFn: automation.getBuilderOptions, staleTime: Infinity });
}

function useWorkflow(automationId: string) {
  return useQuery({
    queryKey: qkWorkflow.workflow(automationId),
    queryFn: () => automation.getWorkflow(automationId),
    retry: (count, err) => (err as ApiError).status !== 404 && count < 1, // 404 = "no workflow yet", not an error
  });
}

function usePublishWorkflow(automationId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: WorkflowPublishInput) => automation.publishWorkflow(automationId, input),
    retry: false,
    onSuccess: (workflow) => {
      qc.setQueryData(qkWorkflow.workflow(automationId), workflow);
      qc.invalidateQueries({ queryKey: qk.automation(automationId) });
    },
  });
}

// Debounce the caller of this by 300-500ms in the builder UI — see §7.
function useAnalyzeWorkflow() {
  return useMutation({ mutationFn: automation.analyzeWorkflow, retry: false });
}

function useTestAutomation() {
  return useMutation({ mutationFn: automation.testAutomation, retry: false });
}

function useMediaAutomationStatus(mediaIds: string[]) {
  return useQuery({
    queryKey: qkWorkflow.mediaStatus(mediaIds),
    queryFn: () => automation.getMediaStatus(mediaIds),
    enabled: mediaIds.length > 0,
    staleTime: 30_000,
  });
}
```

```ts
// api/automation.ts additions
export const automation = {
  // ...existing CRUD + message-template functions...

  getBuilderOptions: () => apiRequest<BuilderOptions>(BASE, "/automation/builder/options"),

  analyzeWorkflow: (input: WorkflowPublishInput) =>
    apiRequest<WorkflowAnalyzeResult>(BASE, "/automation/workflow/analyze", { method: "POST", body: input }),

  testAutomation: (input: AutomationTestInput) =>
    apiRequest<AutomationTestResult>(BASE, "/automation/test", { method: "POST", body: input }),

  publishWorkflow: (automationId: string, input: WorkflowPublishInput) =>
    apiRequest<Workflow>(BASE, `/automation/${automationId}/workflow`, { method: "POST", body: input }),

  getWorkflow: (automationId: string) =>
    apiRequest<Workflow>(BASE, `/automation/${automationId}/workflow`),

  getMediaStatus: (mediaIds: string[]) => {
    const params = mediaIds.map((id) => `instagram_media_id=${encodeURIComponent(id)}`).join("&");
    return apiRequest<Record<string, Automation>>(BASE, `/automation/media-status?${params}`);
  },

  // list() should now optionally accept a filter:
  listByMedia: (instagramMediaId: string) =>
    apiRequest<Automation[]>(BASE, `/automation?instagram_media_id=${encodeURIComponent(instagramMediaId)}`),
};
```

## 10. Screen / UX recommendations

### Workflow Builder screen (new)
- A vertical step list (drag-to-reorder sets `step_order`), each step a card showing its type icon +
  summary (e.g. "Send DM: 'Here you go! …'").
- "+ Add Step" opens a type picker sourced from `useBuilderOptions().step_types` — never hardcode the
  four types.
- Each step type gets its own config sub-form matching §5's shape exactly:
  - `SEND_DM` / `PUBLIC_REPLY`: a **Message** field with two radio options, matching the existing
    Message Template screen's design system rather than introducing new components:
    - **Custom message** (default, and what any existing saved workflow with a plain `message_template`
      loads into): the existing textarea with the `{{token}}` placeholder helper
      (`supported_variables` from builder options) + live preview. Writes `config.message_template`,
      omits `config.template_id`.
    - **Use existing template**: a `[ Select template ▼ ]` populated from `GET /message-templates`
      (already creator-scoped — no new endpoint needed), showing name + type badge + a content preview
      per option. Selecting one shows a read-only preview of `content` (reuse the Message Template
      screen's own preview rendering) and writes `config.template_id`; leave `config.message_template`
      unset — the backend fills it in when you call analyze/publish. Filter the dropdown by the
      template's `type` (`DM` for a `SEND_DM` step, `PUBLIC_REPLY` for a `PUBLIC_REPLY` step; `GENERIC`
      applies to either) — purely a client-side filter, `type` is already on every list item.
    - When loading an **existing published workflow** into the builder, reconstruct which radio is
      selected from the step's own config: `template_id` present → "Use existing template" (preselect
      that template, note it may have been edited/deleted since — see below); otherwise →
      "Custom message" with `message_template` as the textarea's initial value.
    - If a selected template has since been deleted or edited, that's surfaced as an `analyze`/`publish`
      error (`field: "template_id"`), not a client-side concern — show it inline like any other step
      error and let the creator re-pick or switch to Custom.
  - `SEND_DM` additionally: an optional button list editor (max 3, per §6's rules — validate client-side
    before calling analyze/publish for instant feedback), available identically in both Custom and
    Template mode (a `MessageTemplate` never carries buttons of its own).
  - `HIDE_COMMENT`: no config UI at all — just the step card.
  - `WAIT_FOR_MESSAGE`: interaction-type checkboxes (Message / Button tap) + a timeout-hours number
    input (default 24).
- Run `useAnalyzeWorkflow()` debounced on every edit; render `errors[]` inline per step (matched by
  `step_order`) and `warnings[]` as dismissible badges.
- "Publish" button calls `usePublishWorkflow()` — disable while `errors.length > 0` from the last
  analyze call, confirm with a dialog if replacing an existing ACTIVE version ("this creates a new
  version; in-progress conversations keep running on the old one").
- A "Test" panel/button opens a modal taking a sample comment (+ optional username/media), calls
  `useTestAutomation()`, and renders the returned `steps[]` as a simple top-to-bottom chat/action
  preview.

### Media gallery — "Create Automation" per post
- Each `CreatorMedia` card gets a **dedicated "Create Automation" action**, separate from any "View on
  Instagram" link (`permalink`) — **this is the fix for the earlier bug report** where tapping media
  incorrectly opened Instagram instead of automation creation.
- Fetch `useMediaAutomationStatus(visibleMediaIds)` once per gallery page/viewport and show an
  "Automation attached" badge on cards with an entry in the returned map.
- Tapping "Create Automation" navigates to the create form with `instagram_media_id` pre-filled from
  that card — the resulting automation is `SPECIFIC_MEDIA` automatically, no extra field for the user to
  set.

### Automation list / detail
- Show whether an automation is `ALL_MEDIA` or `SPECIFIC_MEDIA` (and if the latter, which post — you may
  need to resolve `instagram_media_id` back to a `CreatorMedia` via `GET /media/{id}` if you don't
  already have it cached from the gallery).
- Show whether it has a published workflow (`GET /automation/{id}/workflow` — 404 means "legacy
  single-message only") vs. still running on `message_template`/`link` alone.

## 11. What is genuinely NOT implemented (don't build against these)

- **No creator-facing execution history/log.** `instagram.workflow_executions`/`workflow_execution_steps`
  are real, fully tracked tables, but **no API route exposes them** — a creator cannot see "did my
  workflow run for this comment, which step is it on, did it fail" from the frontend today. The only
  preview mechanism is the dry-run `POST /automation/test`, which never touches real execution state.
  If product wants a "delivery log" / "execution history" screen, that requires a new backend endpoint
  first — this is the same class of gap as the pre-existing `MessageDelivery` table having no read API
  (see the main handbook's Chapter 18).
- **No time-based (non-message) wait step.** Only `WAIT_FOR_MESSAGE` (an external-event pause) exists;
  there's no "wait 2 hours then continue" step type.
- **No branching/conditional steps.** `WorkflowStepInput.condition` exists as a field but is **not
  currently read or interpreted by the engine anywhere** (confirmed — no code path evaluates it). Do
  not build a conditional-branching UI implying it works; treat `condition` as reserved/unused.
- **No retry policy on step failure.** A failed step fails the whole execution immediately — there is no
  automatic retry (explicitly noted as future work in the engine's own source).
- **Template-library integration now exists** (see §8's `SendDmStepConfig`/`PublicReplyStepConfig` and
  §10's builder UX). A `SEND_DM`/`PUBLIC_REPLY` step can carry `template_id` instead of typing
  `message_template` directly; it's resolved into a materialized `message_template` snapshot at
  analyze/publish time, scoped to the authenticated creator. The snapshot is what gets frozen into that
  published `Workflow` version — editing or deleting the source template afterward never changes an
  already-published version; publishing again (a new version) re-resolves the template's *current*
  content at that moment. Custom-typed messages (no `template_id`) are completely unaffected.
- **Instagram-owned template variables** (`creator_name`, `media_caption`, etc.) are not resolvable in
  workflow step messages yet — only `username`/`keyword`/`comment`/`link` work, same restriction as the
  legacy path. A `MessageTemplate` using `{{creator_name}}` can still be created and used elsewhere, but
  selecting it for a `SEND_DM`/`PUBLIC_REPLY` step is rejected at analyze/publish time
  (`field: "template_id"`) rather than silently sending the literal `{{creator_name}}` to a fan.
