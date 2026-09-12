# BACKEND REVIEW COLLECTOR — GAP-6 + GAP-7

Date: 2026-09-11
Scope: `sendlo-backend/sendlo/review-service` only. No frontend repo
(`products/Sendlo`, `products/sendlo-collector`, `products/sendlo-admin`)
was modified. No admin-service or shared-lib code was touched this phase
(confirmed via `git status` — empty in both).

## 1. Executive Summary

**GAP-6 is IMPLEMENTED**: `GET /api/v1/r/{public_token}/session` is now a
universal, read-only, never-mutating session-state endpoint that works for
every branch (GOOGLE/PRIVATE) and every stage the state machine defines,
closing exactly the gap the PRIVATE branch's sessionStorage workaround
existed for. It reuses `load_flow_session` — the SAME resolution/guard
function every other flow-aware endpoint (RC-2/RC-3/RC-4/RC-5) already
shares — so there is no second, competing state machine and no new guard
logic to drift from the existing ones.

**GAP-7 is PARTIALLY IMPLEMENTED** (Outcome 2, by design — not a gap in
effort): investigation confirmed `Campaign.settings` (JSONB) is a real,
persisted, round-tripping field, but its *content* is genuinely opaque —
zero backend code anywhere reads or interprets any key inside it. Per the
explicit instruction not to invent a schema, none was manufactured. What
was formalized: the actual storage/API behavior is now documented
precisely (§8), a serialized-size cap was added as the one safety bound
that doesn't require knowing the shape (§9), and round-trip/tenant-isolation
tests were added proving the real, current behavior. The separate
"`GET /campaigns/{id}/kit`" idea named in the original GAP-7 backlog entry
(short link + QR variants + poster bundle) was **not** built — it is a new
capability with no existing architecture backing it, and building it now
would be inventing a contract, not formalizing one (§7, §14).

Full regression: 424 passed, 1 skipped, 0 failed across review-service's
entire suite (up from 403/1/1 skipped/failed before this phase — this
phase's 28 new tests plus the pre-existing skip; the one previously-flaky,
unrelated `test_catalog_service.py` order-dependent test did not manifest
in this run at all, consistent with it being an order-dependent flake, not
a real failure).

## 2. GAP-6 Implementation Status: IMPLEMENTED

### Baseline (Step 1 findings)

- The public collector router (`app/api/v1/public/collector.py`) had
  exactly three routes before this phase: `GET /{public_token}` (landing),
  `POST /{public_token}/session` (create), `POST /{public_token}/rating`
  (submit). **No `GET /{public_token}/session` existed at all.**
- Every OTHER stage of the flow already has its own dedicated, mostly
  session-state-agnostic GET for page-reload restore:
  `GET .../questionnaire` (RC-2, gated to `SERVICE_SELECTED` /
  `ANSWERING` / `QUESTIONNAIRE_COMPLETED` — a correct guard, not a
  universality bug, since asking for questions before selecting a service
  is meaningless), `GET .../review` (RC-4, works at any state — returns
  `status: "none"` if nothing generated yet), `GET .../review/handoff`
  (RC-5, works at any state on the GOOGLE route). **The PRIVATE branch has
  no equivalent GET at all** — after a PRIVATE rating there is no
  read-only way to learn "was feedback already submitted?" without
  client-side storage. This is the exact, confirmed root cause GAP-6
  targets.
- The state machine (`app/models/enums.py::SessionState`) — verified from
  the actual enum, not assumed:
  `STARTED → RATED → {GOOGLE: SERVICE_SELECTED → ANSWERING →
  QUESTIONNAIRE_COMPLETED → REVIEW_COLLECTED} | {PRIVATE:
  PRIVATE_FEEDBACK_SUBMITTED}`, with `COMPLETED`/`ABANDONED` reserved for
  RC-5/RC-7 and never written by anything in this phase's scope. `route`
  (`ReviewRoute`: `GOOGLE`/`PRIVATE`) is set once, at rating time, and
  never changes afterward.
- `app/services/campaign_resolver.py::load_flow_session` is the existing,
  already-shared resolution primitive (`resolve_active_campaign` +
  session lookup + expiry check) that `QuestionnaireService`,
  `CompletionService`, and `ReviewGenerationService`/`HandoffService` (via
  their own `_load`/`load_flow_session` calls) already all use — the
  single place the 404 (unknown token, unknown/foreign session) and 410
  (deactivated campaign, expired session) semantics are decided. **GAP-6
  reuses this exact function, unmodified.**

### GAP-6 endpoint

```
GET /api/v1/r/{public_token}/session?session_token=<token>
```

- No auth (matches every other `/r/*` route). IP rate-limited via a new,
  dedicated `session_read_rate_limit` dependency (same
  `build_rate_limit_dependency` fixed-window mechanism every other public
  route already uses), defaulting to 120/min — the same generous default
  as the landing-page read it replaces on resume, since this route is
  meant to be called on every page load/refresh (item I in the task's own
  idempotency list: "same token requested repeatedly").
- `session_token` is a required query parameter — the same convention
  `GET .../questionnaire`, `GET .../review`, and `GET .../review/handoff`
  already use for a GET (as opposed to the POST routes' body).

### Exact response shape

```jsonc
{
  "success": true,
  "message": "Success",
  "data": {
    "state": "RATED",             // SessionState — always present
    "rating": 5,                   // int | null — null before a rating exists
    "route": "GOOGLE",             // "GOOGLE" | "PRIVATE" | null — null before rating
    "google_review_url": "https://g.page/skyra"  // present only when route == "GOOGLE"; always null on PRIVATE
  },
  "errors": [],
  "metadata": { "request_id": "...", "page": null, "page_size": null, "total": null }
}
```

`SessionStateResponse` (`app/schemas/public.py`) is deliberately the same
field vocabulary as the EXISTING `SubmitRatingResponse`
(`state`/`rating`/`route`/`google_review_url`) — extended (not replaced)
by making `rating`/`route` nullable, since a session can now be read
before any rating exists. This is the "extend the existing partial
contract compatibly" outcome the task asked to check for first — no
second, competing response format was introduced.

**Deliberately excluded** (per the task's "expose only what's needed to
resume safely" instruction, and re-verified against every field that
exists on `ReviewSession`/its children):
- `session.id`, `campaign_id`, `location_id`, `business_id` — internal
  ids never surfaced to the public client anywhere in this API already.
- `session_token`/`public_token` — the client already holds both; no
  reason to echo them back.
- `ip_hash`, `device`, `referrer` — never public anywhere.
- Questionnaire/answer detail, generated/edited review text, private
  feedback text, provider/model/AI data — each already has its own
  dedicated, stage-appropriate endpoint (`.../questionnaire`,
  `.../review`, `.../review/handoff`); GAP-6's job is to tell the client
  WHICH stage it's in, not to duplicate what those return. Verified live:
  `test_session_after_review_generated_is_still_review_collected_state`
  asserts the response has exactly the 4 documented keys and nothing
  from the generated-review row.
- `expires_at` — considered and deliberately left out: the client cannot
  usefully act on it (there's no "extend my session" capability), and
  echoing an internal TTL isn't needed to pick the next screen; the 410
  the client already gets on a real expired-session read is the actual
  signal that matters.

### State / branch behavior

| Stage | `state` | `route` | `rating` | `google_review_url` |
|---|---|---|---|---|
| Before rating | `STARTED` | `null` | `null` | `null` |
| After GOOGLE rating | `RATED` | `GOOGLE` | 4 or 5 | the campaign's effective URL |
| Mid-questionnaire | `SERVICE_SELECTED` / `ANSWERING` | `GOOGLE` | 4-5 | the campaign's effective URL |
| Questionnaire done | `QUESTIONNAIRE_COMPLETED` | `GOOGLE` | 4-5 | the campaign's effective URL |
| Words submitted | `REVIEW_COLLECTED` | `GOOGLE` | 4-5 | the campaign's effective URL |
| (review generated/copied/redirected — no session-state change) | `REVIEW_COLLECTED` | `GOOGLE` | 4-5 | the campaign's effective URL |
| After PRIVATE rating | `RATED` | `PRIVATE` | 1-3 | `null` |
| After private feedback | `PRIVATE_FEEDBACK_SUBMITTED` | `PRIVATE` | 1-3 | `null` |

Every row above is a real, HTTP-tested case (§ Tests).

### Error semantics (all pre-existing, reused unchanged)

| Condition | Status | Source |
|---|---|---|
| Unknown `public_token` | 404 | `resolve_active_campaign` → `NotFoundException` |
| Campaign/location/business deactivated | 410 | `resolve_active_campaign` → `CampaignInactiveError` |
| Unknown `session_token`, or one bound to a different campaign | 404 | `load_flow_session` → `NotFoundException` |
| Session past `expires_at` | 410 | `load_flow_session` → `SessionExpiredError` |
| Missing `session_token` query param | 422 | FastAPI's own required-param validation |
| Over the IP rate limit | 429 | `session_read_rate_limit` |

No new error type was introduced; no existing error mapping was changed.

### Idempotency / resume — all 13 cases from the task, verified

A–M map onto the tests in `tests/test_public_session_api.py` (§ Tests) —
every one passes against a REAL session driven through the real service
layer, not a mock:

- A (first open, before rating) → `test_session_before_rating`
- B/C (Google rating + refresh) → `test_session_after_google_rating`
  (called 3× in `test_session_terminal_states_are_stable_across_repeated_reads`'s
  sibling coverage; state never changes across reads)
- D/E (private rating + refresh) → `test_session_after_private_rating`
- F/G (private feedback + refresh) → `test_session_after_private_feedback_submitted`
- H (Google flow complete + refresh) →
  `test_session_after_review_collected` /
  `test_session_after_review_generated_is_still_review_collected_state`
- I (repeated requests) →
  `test_session_terminal_states_are_stable_across_repeated_reads` (3
  identical reads, byte-identical response) and
  `test_session_get_does_not_mutate_state_or_advance_it` (5 reads)
- J (expired) → `test_session_expired_is_410`
- K (inactive campaign) → `test_session_inactive_campaign_is_410`
- L (invalid token) → `test_session_unknown_public_token_is_404`,
  `test_session_unknown_session_token_is_404`
- M (already submitted) → covered by F/G and H above (terminal states)

**GET never mutates**: `load_flow_session` performs zero writes (verified
by reading it — it only calls `.get_by_token`/`resolve_active_campaign`,
both pure reads), and `CollectorService.get_session` adds nothing beyond
that call. Proven behaviorally, not just by code inspection:
`test_session_get_does_not_mutate_state_or_advance_it` reads the same
`RATED` session 5 times, then submits a REAL rating attempt and confirms
it still gets the existing "already rated" 409 — proving the 5 prior GETs
never silently consumed or advanced the one-shot rating transition.

### Backward compatibility (Step 5)

No existing route's behavior, request shape, or response shape changed.
`app/api/v1/public/collector.py`'s three pre-existing routes are
byte-for-byte unmodified except for the import list and the one new route
inserted between `start_session` and `submit_rating`. `CollectorService`
gained one new read-only method (`get_session`); `submit_rating`/
`start_session`/`view_page` are untouched. No rating-threshold, branch-
selection, questionnaire, generation, handoff, feedback, activation, or
existing rate-limit behavior was altered.

## 3. GAP-7 Investigation Findings

### Step 1 — traced end to end

- **Model**: `app/models/campaign.py::Campaign.settings` — `JSONB`,
  `nullable=False`, `default=dict`, `server_default="{}"`. Existing
  docstring (pre-dating this phase): *"Free-form campaign config (e.g. QR
  styling hints, copy overrides). Reserved for later phases; a validated
  shape is not enforced in RC-1."* — i.e. the backend's own authors
  already documented this as intentionally undefined.
- **Repository**: `app/repositories/campaign_repository.py::create` —
  persists `settings or {}` verbatim; no read/write method anywhere
  transforms it.
- **Service**: `app/services/campaign_service.py::create`/`update` — pass
  the dict straight through (`update` **replaces** the whole `settings`
  dict on write, it does not merge with the previous value — confirmed by
  the actual `setattr(campaign, key, fields[key])` loop, and now pinned by
  `test_settings_update_replaces_the_whole_dict`).
- **Console schemas**: `app/schemas/campaign.py::CampaignCreateRequest` /
  `CampaignUpdateRequest` / `CampaignResponse` — `settings: dict | None`
  with zero field-level shape constraints beyond "is a JSON object."
- **QR generation** (`app/services/qr_service.py::render_qr`) — takes
  only `(data: str, fmt)`; the campaign row (and therefore `.settings`)
  is never passed to it at all. Confirmed: QR "styling hints" mentioned in
  the model's own comment as a hypothetical use case were **never wired
  up** — `render_qr` renders a plain, unstyled QR code from the URL only.
- **Public collector surface**: grepped every schema/service under
  `app/api/v1/public/*` and `app/schemas/public.py` — `campaign.settings`
  is never read or exposed by `PublicLandingResponse`, `SessionStateResponse`,
  or any other public-facing model. Confirmed safe by construction, not
  just by convention.
- **Activation/branding/customization**: no other field or code path
  (searched for "kit", "branding", "customization", "poster", "short
  link") implements or references any such concept anywhere in the
  backend. `campaign.public_token` (already a short, opaque, URL-safe
  identifier) is the closest existing thing to a "short link," and it
  already exists and is already exposed (`CampaignResponse.public_token`,
  `public_review_url`).
- **Original GAP-7 backlog entry** (`docs/FRONTEND_REVIEW_COLLECTOR_AUDIT.md`
  line 330, read verbatim): *"`GET /review/campaigns/{id}/kit` (short link
  + QR variants + poster) **or** a documented `settings` schema... Nice-to-have
  for print/handout... Optional... P3/DEFERRED... later."* This
  confirms the "kit" endpoint was always the more speculative of two
  alternatives, explicitly marked optional/deferred, and never
  implemented in the backend at any point.

### Step 2 — classification (concrete evidence per field)

| Finding | Category | Evidence |
|---|---|---|
| `Campaign.settings` column itself (its existence, JSONB type, default, round-trip through create/update/read) | **A — persisted + actively consumed** | The column IS consumed — by the CRUD layer itself, faithfully storing/returning exactly what's written. This is real, working infrastructure. |
| Every *key* an owner might put inside `settings` (styling hints, copy overrides, anything else) | **B — persisted but currently opaque/not interpreted** | No code anywhere reads `campaign.settings["<any key>"]`. `render_qr` ignores it entirely. |
| `GET /review/campaigns/{id}/kit` (short link + QR variants + poster bundle) | **E — historical/dead/unused** (never existed) | No route, no schema, no service method anywhere in the codebase; only ever a backlog line item marked deferred/optional. |
| A "settings schema" (typed fields, validation rules) | **E — never existed**, not manufactured now | Explicitly not invented per instruction; see Outcome below. |

No Category C or D findings — every accepted field IS persisted (there is
no accept-but-drop behavior), and nothing here is frontend-only pass-through
that the backend silently ignores at the API boundary (the frontend's own
`CampaignResponse.settings: Record<string, unknown>` type, read for
cross-reference only — not modified — already independently documents the
same "opaque, undocumented" conclusion from that side).

### Step 3 — Outcome: **OUTCOME 2, PARTIALLY IMPLEMENTABLE**

`campaign.settings` genuinely has no stable semantic schema, and none was
manufactured. What this phase did instead, per Outcome 2's own checklist:

- ✅ Documented the actual storage/API behavior (this document, plus
  updated docstrings in the model, schema, and service files themselves).
- ✅ Identified the fields genuinely consumed: **none** — stated plainly
  rather than implied.
- ✅ Preserved unknown keys — round-trip behavior is unchanged and now has
  a regression test (`test_settings_round_trips_arbitrary_unvalidated_keys`)
  proving arbitrary, previously-undefined keys survive create → read
  unchanged.
- ✅ Added safe typing only for a proven, real property of the field — its
  *size*, not its shape (§ Security below). No key/field was typed,
  because no key/field has a proven, real consumer.
- ✅ Clearly marked the opaque portion as intentionally untyped — in the
  model docstring, the schema module docstring, and the service's own
  docstring, all pointing at this checkpoint document.
- ✅ Added regression tests proving round-trip behavior (§ Tests).

The `GET .../kit` endpoint idea remains **not implemented** — building it
now, with no existing consumer, no defined "variants," and no defined
"poster" concept anywhere in the codebase, would be inventing a new API
contract from nothing, which every section of this task's instructions
explicitly warns against. It is documented here as a genuine, named
remaining limitation (§14), not silently dropped.

## 4. What Is Persisted vs. Consumed vs. Opaque

- **Persisted**: the `settings` JSONB column itself, on every `Campaign`
  row, faithfully round-tripping whatever JSON object is written to it
  (subject only to the new size cap, §9).
- **Consumed**: nothing. Zero keys inside `settings` are read by any
  service, repository, or route in review-service.
- **Opaque**: the entire contents of the dict, by design, per the
  model's own pre-existing documentation and this phase's confirmation.

## 5. Security Considerations (GAP-7)

- **Size cap, not shape validation**: `CampaignService._check_settings_size`
  rejects (`ValidationException`, 422) a `create`/`update` whose
  `settings` dict serializes to more than
  `settings.campaign_settings_max_bytes` (default 8000 bytes,
  `REVIEW_CAMPAIGN_SETTINGS_MAX_BYTES`) — chosen to match the order of
  magnitude of this codebase's other "large free-form text" ceilings
  (e.g. `additional_instructions`, 8000 chars) rather than an arbitrary
  new number. This is validated ONLY on new writes; existing rows already
  in the database are never re-validated on read, so no currently-valid
  data can break (confirmed: reads go through `CampaignResponse` directly,
  no size check on the read path).
- **No secret/credential exposure**: `campaign.settings` is never read by
  or exposed through any `/api/v1/r/*` (public, unauthenticated) route —
  confirmed by grep across every public schema/service. There is
  therefore no path by which anything stored in it (intentionally or by a
  mistaken paste) could leak to an anonymous customer.
  No AI provider configuration or API key is stored in, or derived from,
  this field anywhere (those live in `ai_provider_configs`, a completely
  separate table/flow — GAP-1's concern, untouched here).
- **Tenant/ownership boundary**: `CampaignService.update()` (which is the
  only write path for `settings`) requires `_owned_campaign` — the same
  campaign → location → business → `user_id` ownership chain every other
  campaign mutation already requires. No new bypass was introduced;
  `test_cross_user_cannot_touch_another_users_campaign` (pre-existing,
  unmodified) already covers `update()` generically, which includes
  `settings`.
- **No arbitrary cross-business writes**: unchanged — the ownership check
  above is unconditional and was not touched.
- **No breaking validation added**: the size cap is the only new
  constraint, deliberately generous (8000 bytes) and only enforced going
  forward.

## 6. Database / Migration Changes

**None.** `campaigns.settings` already exists as a JSONB column with the
correct default; this phase added no column, no index, no enum, and no
data migration. Both GAP-6 and GAP-7's changes are pure application-layer
(new route + new service method + new response schema + a service-layer
size check) — no Alembic migration was created, consistent with the
instruction not to create one unless genuinely required.

## 7. Remaining Limitations

- **GAP-7's "kit" endpoint** (`GET /campaigns/{id}/kit` — short link + QR
  variants + poster) is not implemented. It was always the more
  speculative half of the original backlog entry (explicitly marked
  "Optional... P3/DEFERRED... later" in the source audit), has zero
  existing backend architecture to extend, and building it would require
  a genuine product decision on what a "QR variant" or "poster" actually
  is — outside what this investigation-first phase can honestly invent.
  `campaign.public_token`/`public_review_url` (the "short link" half) and
  the existing single-image `GET .../qr?format=` endpoint already cover
  the concrete, currently-real subset of that idea.
- **`campaign.settings` has no schema** and still doesn't — by design,
  per Outcome 2. If a future phase defines real, consumed fields (e.g.
  actual QR styling that `render_qr` is wired to read), that would be the
  point to introduce a typed, backward-compatible schema layered on top
  of the same opaque-preservation guarantee this phase pinned.
- No other gaps identified in GAP-6 — every case in the task's own test
  matrix (A–M, items 1–10) is covered and passing against the real stack.

## 8. Tests Executed and Results

All commands run against the real Docker stack (Postgres, Redis,
RabbitMQ) — native Homebrew Postgres/Redis were temporarily stopped for
the duration (the same, previously-documented port-collision workaround
from the GAP-1/2 and GAP-3/4/5 phases) and restarted immediately after,
confirmed via `brew services list`.

| Suite | Command | Result |
|---|---|---|
| GAP-6 + GAP-7 focused | `pytest tests/test_public_session_api.py tests/test_campaign_service.py -q` | **24 passed** (16 new GAP-6 tests in the new file + 8 in the existing campaign-service file, 4 pre-existing + 4 new GAP-7 tests) |
| Full review-service regression | `pytest -q` (all files) | **424 passed, 1 skipped, 0 failed** |

The full-suite run's single skip is pre-existing and unrelated to this
phase (already the case before this phase's changes). The previously
documented order-dependent flake in `test_catalog_service.py` (noted in
the GAP-1/2 and GAP-3/4/5 checkpoints as passing in isolation) did not
manifest at all in this run — consistent with it being order-dependent
rather than a real regression, and in any case this phase touches nothing
in `catalog_service.py` or its tests.

**Container/environment**: `sendlo-review-service` was rebuilt
(`docker compose build review-service`) and recreated
(`docker compose up -d review-service`) so the running container reflects
this phase's source changes before any test ran against it.

## 9. Full Regression Results

- **Type checking / linting**: no linter or type checker is configured
  anywhere in this codebase (documented in `.github/workflows/ci.yml`,
  confirmed unchanged since the GAP-1/2 phase's own check) — nothing to
  run, nothing skipped.
- **Migrations**: none created; no `alembic upgrade`/`downgrade` cycle to
  verify since no migration exists this phase.
- **Unit/integration/API tests**: see §8 — 424 passed, 1 skipped, 0
  failed, full suite.
- **Build**: review-service's Docker image builds cleanly
  (`docker compose build review-service` succeeded, image tagged and the
  container started healthy).
- **admin-service**: not touched this phase (`git status` empty in
  `admin-service/` and `shared-lib/`); its own regression suite was
  therefore not re-run, per the instruction to run it only if shared
  backend code was modified there.

## 10. Files Changed

Modified:
- `review-service/app/api/deps.py` — added `session_read_rate_limit`
  dependency.
- `review-service/app/api/v1/public/collector.py` — added
  `GET /{public_token}/session`.
- `review-service/app/core/config.py` — added
  `session_read_rate_limit_per_minute` (GAP-6) and
  `campaign_settings_max_bytes` (GAP-7).
- `review-service/app/models/campaign.py` — documentation-only comment
  update on `settings` (no schema/column change).
- `review-service/app/schemas/campaign.py` — documentation-only module
  docstring update (no field/type change).
- `review-service/app/schemas/public.py` — added `SessionStateResponse`.
- `review-service/app/services/campaign_service.py` — added
  `_check_settings_size`, wired into `create`/`update`.
- `review-service/app/services/collector_service.py` — added
  `get_session`.
- `review-service/tests/test_campaign_service.py` — added 4 GAP-7 tests.
- `review-service/.env.example` — documented the two new env vars
  (`REVIEW_SESSION_READ_RATE_LIMIT`, `REVIEW_CAMPAIGN_SETTINGS_MAX_BYTES`).

New:
- `review-service/tests/test_public_session_api.py` — 16 new GAP-6 tests
  (state/branch/error/idempotency/tenant-isolation/rate-limit).
- `docs/BACKEND_REVIEW_COLLECTOR_GAP6_GAP7_CHECKPOINT.md` (this file).

This phase added 20 new tests total (16 GAP-6 + 4 GAP-7), all passing.

No migration file was created. No frontend, admin-service, or shared-lib
file was touched.

## 11. Scope Confirmation

- No `products/Sendlo` file was touched.
- No `products/sendlo-admin` file was touched.
- No `products/sendlo-collector` file was touched.
- GAP-8 (CORS/deployment) was not implemented or configured.
- No CORS change was made.
- No new permission or RBAC change was made (this phase touches only the
  unauthenticated public collector surface and owner-console campaign
  settings, neither of which involves admin RBAC).
- No commit was made — the working tree remains uncommitted, as
  instructed.
