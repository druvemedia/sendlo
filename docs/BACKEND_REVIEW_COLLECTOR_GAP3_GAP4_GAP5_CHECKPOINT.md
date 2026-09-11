# BACKEND REVIEW COLLECTOR — GAP-3 + GAP-4 + GAP-5

Date: 2026-09-11
Scope: `sendlo-backend/sendlo/review-service` only. No frontend repo
(`products/Sendlo`, `products/sendlo-collector`, `products/sendlo-admin`)
was modified. No admin-service or shared-lib code was touched this phase
(GAP-1/GAP-2's changes there stand as previously checkpointed and
unmodified).

## 1. Executive Summary

All three gaps are **IMPLEMENTED** using only existing persistence models
and, where one already existed, the exact same resolution logic the
public collector uses — no duplicate schema, no invented capability. GAP-3
adds two new read-only endpoints over `ReviewCollection` and
`PrivateFeedback` (the two authoritative completion tables RC-3 already
writes), each scoped to a business the caller owns. GAP-4 adds one new
read-only endpoint that calls the SAME `CatalogRepository.
get_published_version_for_service` the public collector's
`select_services` step calls, so the owner preview is provably the same
questionnaire a new customer session would be pinned to. GAP-5 adds one
new read-only catalog-discovery endpoint whose ids were verified live,
via HTTP, to be exactly what the pre-existing `niche_id` /
`enabled_service_ids` inputs already accept. 38 new tests, all passing
against the real Docker stack (Postgres, Redis, RabbitMQ, and a real
template-based AI questionnaire generator — no mocks).

## 2. Baseline

- `git status` at the start of this phase: only the GAP-1/GAP-2 diff from
  the prior checkpoint was present (see that checkpoint's own baseline
  section); branch `main`, no new commits.
- review-service's three API surfaces, confirmed from `app/api/router.py`'s
  own docstring: **console** (`/api/v1/review/*`, creator JWT, Nginx
  catch-all vhost), **public** (`/api/v1/r/*`, no auth, IP rate-limited,
  `sendlo.one` vhost), **internal** (`/api/v1/internal/*`,
  `ADMIN_SERVICE_CREDENTIAL`, no public Nginx location). GAP-3/4/5 are all
  owner-facing, so all three live on the **console** surface.
- Traced the full customer data lifecycle end to end by reading the real
  models: `ReviewSession` (state machine) → `SessionSelectedService` /
  `SessionAnswer` (RC-2 questionnaire, GOOGLE branch only) →
  `ReviewCollection` (customer's own words, GOOGLE branch) →
  `GeneratedReview` (AI output + customer edit, GOOGLE branch) →
  `ReviewHandoff` (copy/redirect tracking, GOOGLE branch) — OR —
  `PrivateFeedback` (PRIVATE branch, submitted directly from RATED, no
  questionnaire ever runs on this branch). Confirmed via
  `SessionState` in `app/models/enums.py`: the PRIVATE branch has no
  `SERVICE_SELECTED`/`ANSWERING`/`QUESTIONNAIRE_COMPLETED` states at all —
  it goes `RATED → PRIVATE_FEEDBACK_SUBMITTED` directly. This is the
  authoritative reason GAP-3's feedback items carry no services/
  questionnaire-version fields (§3).
- Confirmed the RC-6 owner analytics surface
  (`app/services/analytics_service.py`, `app/repositories/
  analytics_repository.py`) as the closest existing precedent for an
  owner-scoped, filterable, read-only report: `business_id` as a required
  query parameter, `campaign_id`/`location_id` as optional narrowing
  filters, ownership validated via `BusinessRepository.get_owned` +
  `AnalyticsRepository.location_belongs_to_business`/
  `campaign_ids_in_scope`, an explicitly-requested id outside scope → 404.
  GAP-3 reuses these two `AnalyticsRepository` methods directly rather
  than re-deriving the same join.
- Confirmed the questionnaire catalog/versioning model
  (`app/models/question_set.py`, `app/repositories/catalog_repository.py`):
  exactly one `PUBLISHED` `QuestionSetVersion` per `QuestionSet` (partial-
  unique index); `QuestionSet.business_id IS NULL` = global template,
  set = a business-specific override, resolved business-override-first via
  `CatalogRepository.get_published_version_for_service` — the SAME method
  `QuestionnaireService.select_services` (the public collector's pin-a-
  session-to-a-version step) already calls.
- Confirmed the niche/service catalog model (`app/models/niche.py`,
  `app/models/service.py`) and that `Business.niche_id` /
  `business_service_offering_service.py`'s `enabled_service_ids` already
  accept real `Niche.id`/`Service.id` values, validated server-side
  (`BusinessService._validate_niche_id`,
  `BusinessServiceOfferingService.set_enabled`'s unknown-id 404) — GAP-5
  needed no id-mapping layer.
- Confirmed admin-service's `list_page` + `ResponseMetadata(page,
  page_size, total)` pagination convention (`sendlo_shared.responses`,
  used by `admin-service/app/api/v1/audit_logs.py`) as the shared,
  cross-service pagination contract, and reused it for GAP-3 rather than
  inventing a different shape.
- Confirmed via `git grep` and direct reads that no persistence model
  already covers GAP-3/4/5's needs beyond what's read here — no new table
  or column was created for any of the three gaps.

## 3. GAP-3 Owner Reviews / Feedback

**Design decision — two endpoints, not one.** `ReviewCollection` (GOOGLE
branch) and `PrivateFeedback` (PRIVATE branch) are genuinely different
authoritative tables with different columns and, per the state-machine
finding above, different *available* data (the PRIVATE branch never
selects services or runs a questionnaire). Merging them into one
polymorphic "activity" row would require inventing fields that cannot
exist on one branch. Every existing console feature already maps 1:1 onto
its backing table (campaigns → `Campaign`, business services →
`business_services`, drafts → `QuestionSetVersion`) rather than
synthesizing a cross-model view, so `GET /api/v1/review/reviews` (backed
by `ReviewCollection`) and `GET /api/v1/review/feedback` (backed by
`PrivateFeedback`) follow that same convention. The GOOGLE/PRIVATE branch
"filter" required by the task is therefore the choice of endpoint, not a
query parameter — there is no unified row in the database to filter a
branch out of.

**Authoritative sources** (no analytics counters, nothing derived,
nothing fabricated):
- Reviews: `ReviewCollection` (the customer's completion record) +
  `GeneratedReview` (current attempt's `generated_text`/`edited_text`,
  batched via a new `list_current_for_sessions`) + `ReviewHandoff`
  (copy/redirect status, batched via a new `list_for_sessions`) +
  `SessionSelectedService` joined to `Service` (services picked, batched
  via a new `list_selected_services_for_sessions`) + `ReviewSession.state`
  (submission status).
- Feedback: `PrivateFeedback` + `ReviewSession.state`. Nothing else — the
  PRIVATE branch has nothing else to join.

Every batch method above was added specifically so a page of N rows costs
a small, FIXED number of queries (1 count + 1 main join + up to 3 batch
lookups = 5 for reviews, 2 for feedback), never N+1.

## 4. GAP-3 API Contract

Both endpoints live on the console surface, mounted at `/api/v1/review/*`
via `app/api/v1/console/review_inbox.py`.

### `GET /api/v1/review/reviews`

| | |
|---|---|
| Auth | creator JWT (`get_current_user_id`) |
| Ownership | `business_id` must be owned by the caller; `campaign_id`/`location_id`, if given, must belong to that business |
| Query params | `business_id` (required, UUID) · `campaign_id` (optional, UUID) · `location_id` (optional, UUID) · `rating` (optional, int, **4-5 only** — 422 outside that range) · `date_from`/`date_to` (optional, ISO date, filtered on `submitted_at`) · `page` (default 1, ≥1) · `page_size` (default 25, 1-100) |
| Response `data` | `list[ReviewInboxItem]` — see fields below |
| Response `metadata` | `{page, page_size, total}` |
| Errors | 404 unknown/not-owned business or campaign/location not under it · 422 invalid rating/date range/page bounds · 401 unauthenticated/malformed/wrong-domain JWT |

`ReviewInboxItem` fields: `id`, `session_id`, `campaign_id`,
`location_id`, `rating`, `submission_status` (the live `ReviewSession.
state`), `generation_status` (current attempt's status, `null` if
generation never ran), `generated_text`, `edited_text`,
`services_selected` (list of `{service_id, slug, name,
question_set_version_id}`), `google_redirect` (`{copied, copied_at,
redirected, redirected_at}`), `created_at` (`ReviewCollection.
submitted_at`).

### `GET /api/v1/review/feedback`

Same shape, `rating` constrained to **1-3** instead. `FeedbackInboxItem`
fields: `id`, `session_id`, `campaign_id`, `location_id`, `rating`,
`submission_status`, `feedback_text`, `created_at`
(`PrivateFeedback.submitted_at`). No `services_selected` field exists on
this item type — not merely omitted, structurally absent, since the
PRIVATE branch never populates `SessionSelectedService`.

### Not exposed (deliberately)

`customer_words` (the RC-3 GOOGLE-branch source material — distinct from
the customer-facing `generated_text`/`edited_text`, which IS shown),
`text_value`/`selected_option_ids` (raw per-question answers), `ip_hash`,
`device`, `referrer`, `session_token`, `public_token`,
`generation_input_snapshot`, provider/model/token counts. None of these
appear anywhere in the response schemas, and a dedicated test
(`_scan` in `test_review_inbox_api.py`) asserts none of these
substrings ever appear in a live response body.

### Sorting / pagination

Deterministic: `ORDER BY submitted_at DESC, id DESC` — `id` is a real
tie-break, not decorative, since concurrent submissions can share a
timestamp. `page`/`page_size` follow admin-service's own
`ResponseMetadata` convention exactly. `page_size` is bounded server-side
(`REVIEW_INBOX_MAX_PAGE_SIZE`, default 100) — a request above that 422s
rather than silently being clamped or returning an unbounded table.

## 5. GAP-3 Authorization / Privacy

- `ReviewInboxService._validate_scope` calls `BusinessRepository.
  get_owned(user_id, business_id)` first — an unknown or not-owned
  business is a uniform 404, never a 403 (matches every other console
  route's ownership-safe convention; it does not reveal whether the id
  exists under someone else's account).
- An explicitly-requested `campaign_id`/`location_id` not under that
  business is likewise a 404 (reusing `AnalyticsRepository.
  campaign_ids_in_scope`/`location_belongs_to_business` — the exact
  methods RC-6 analytics already uses and already has coverage for).
- Every row-returning query is additionally scoped by `WHERE business_id
  = :business_id` directly on `ReviewCollection`/`PrivateFeedback`'s own
  denormalized column — even a query built from a since-invalidated scope
  check could not cross a business boundary, because the filter is
  structural, not just a pre-check.
- Verified with a real second business owned by a different `user_id`:
  cross-business reads 404, and each owner's own inbox never contains the
  other's session ids (`test_owner_cannot_read_another_business_inbox`,
  `test_owner_b_sees_only_their_own_review`).
- No customer identity/contact information is stored anywhere on these
  branches to begin with (RC-1/RC-3 lock: `ip_hash` only, no account) —
  there was nothing to add "because it exists in the database"; nothing
  beyond the task's own enumerated field list is exposed.

## 6. GAP-4 Published Questionnaire

`QuestionnaireDraftService.get_owner_published(user_id, business_id,
service_id)` reuses `_owner_scope` (the same ownership + niche-match
check `generate_owner_draft`/`get_owner_draft` already use — zero new
authorization logic to audit for divergence) and then calls
`CatalogRepository.get_published_version_for_service(service_id,
business_id=...)`, **the identical call**
`QuestionnaireService.select_services` makes when a real customer session
picks a service on the public collector. This is not an approximation of
collector compatibility — it is the same function call, so the owner
preview is provably what a new session would be pinned to right now
(§11's task requirement).

`get_published_version_for_service` filters on `status ==
QuestionSetVersionStatus.PUBLISHED` at the SQL level — there is no code
path by which a DRAFT or ARCHIVED row could be returned. `None` means "no
PUBLISHED version exists yet" and maps to a 404, never an empty 200 (a
questionnaire either has a live version or it doesn't — there is no
meaningful "empty list" for a single logical resource here).

Route: `GET /api/v1/review/businesses/{business_id}/services/{service_id}
/questionnaire`, added directly alongside the existing
`.../questionnaire-drafts` routes in
`app/api/v1/console/questionnaire_drafts.py` (same file, same prefix
convention, same dependency) rather than a new file — it shares 100% of
its ownership/scope logic with its sibling draft routes.

Response (`PublishedQuestionnaireResponse`): `id`, `version`, `status`
(always `"PUBLISHED"`), `is_business_override` (computed from the
version's actual parent `QuestionSet.business_id`, not merely echoed from
the request — a business without its own override still resolves to, and
honestly reports, the global template), `published_at`, `question_count`,
`questions` (same `DraftQuestion`/`DraftOption` shape the existing draft
endpoints already return — reused, not reinvented). Deliberately omits
`generation_provider`/`generation_model`/`generation_input_snapshot`/
token counts — authoring internals an owner previewing what customers see
has no need for (verified absent in `test_case_b_published_global_is_returned`).

## 7. GAP-4 Version Semantics

All six cases were driven through the **real** publish/generate/archive
transactions via HTTP (`test_published_questionnaire_api.py`), not
asserted against a mock:

| Case | Test | Result |
|---|---|---|
| A: DRAFT only | `test_case_a_draft_only_no_live_questionnaire` | 404 |
| B: PUBLISHED exists | `test_case_b_published_global_is_returned` | 200, global template, `is_business_override=False` |
| C: new DRAFT generated while older PUBLISHED exists | `test_case_c_draft_over_published_still_returns_published` | still returns the older PUBLISHED version, unchanged |
| D: new version published | `test_case_d_publishing_business_draft_switches_to_the_override` | returns the new PUBLISHED business override |
| E: published version archived/replaced | `test_case_e_archived_version_is_never_returned` | returns only the newest PUBLISHED version; the archived predecessor's id never appears |
| F: business/service mismatch | `test_case_f_wrong_business_service_pair_is_404` | 404 |

Plus: cross-owner access (`test_owner_cannot_read_another_owners_business_questionnaire`)
→ 404, unauthenticated → 401, unknown business → 404.

## 8. GAP-5 Catalog Discovery

`GET /api/v1/review/catalog` (`app/api/v1/console/catalog.py`), backed by
a new read-only `CatalogService.list_catalog_for_console(include_inactive)`
method built entirely from existing `CatalogRepository` calls
(`list_active_niches`/`list_all_niches` — the latter newly added, a
one-line read query — and the pre-existing `list_services_for_niche`).
Response: `{niches: [{id, slug, name, is_active, services: [{id, slug,
name, description, position, is_active}]}]}` — exactly `Niche`'s and
`Service`'s own columns, nothing added.

**Auth decision (documented, not guessed):** creator JWT, same as every
other `/api/v1/review/*` console route — see the rationale in
`app/api/v1/console/catalog.py`'s module docstring. The catalog itself
carries no per-business scoping (it is intentionally a shared reference
table), but this route is reachable only from the authenticated owner
console; consistency with every sibling console route outweighs opening
the one unauthenticated exception on that surface, and the anonymous
public collector already has its own narrower `GET /r/{token}/services`
for the equivalent public-facing need.

Read-only by construction: no `PUT`/`POST`/`PATCH`/`DELETE` route is
registered at `/api/v1/review/catalog` at all
(`test_no_mutation_route_exists_on_the_console_catalog_path` — a write
attempt gets a plain 404/405, not even an auth challenge, because there is
no such route to challenge). Catalog mutation remains exclusively
admin-service-proxied (GAP-1's `/internal/review/catalog`).

`include_inactive` (default `false`) supports the task's "active-only
filtering" requirement in both directions — active-only by default,
opt-in visibility into inactive niches/services when needed.

## 9. GAP-5 Adoption Compatibility

Traced end to end and proven live, not just documented: `GET /catalog` →
owner picks a `niche_id`/`service_id` → the SAME id is passed straight
into the pre-existing `PATCH /businesses/{id}` (`niche_id` field,
validated by `BusinessService._validate_niche_id` against
`CatalogRepository.get_niche_by_id`) and `PUT /businesses/{id}/services`
(`enabled_service_ids`, validated by
`BusinessServiceOfferingService.set_enabled` against
`list_services_for_niche(business.niche_id)`).
`test_catalog_niche_id_is_accepted_by_business_update` and
`test_catalog_service_ids_are_accepted_by_service_adoption` exercise this
exact chain over real HTTP calls and assert the round-trip succeeds with
no translation layer — because none is needed; the ids were never
different to begin with.

## 10. Database / Migrations

One new migration:
`review-service/alembic/versions/a4f8c2d961e7_gap3_inbox_indexes.py`
(`down_revision = "e1c4a9d7f2b3"`, the head this phase started from).

- **Why required:** GAP-3's primary query path is `WHERE business_id =
  :business_id [AND campaign_id = ...] ORDER BY submitted_at DESC, id
  DESC`. Both `review_collections` and `private_feedback` already had a
  single-column `business_id` index and a `(campaign_id, submitted_at)`
  composite (from `b3e7d1a52c98`, built for RC-6 analytics's
  campaign-scoped queries) — neither is sort-optimal for the inbox's
  default, no-campaign-filter view.
- **Affected tables:** `review.review_collections`,
  `review.private_feedback`.
- **Index/query improved:** adds `(business_id, submitted_at)` on both,
  so the business-wide inbox listing stays index-bound instead of falling
  back to a business_id-only index scan + filesort.
- **Upgrade safety:** additive, index-only — no new table, enum, column,
  or data change. Applied cleanly as a single step against the real
  Docker Postgres (already at `e1c4a9d7f2b3`). Downgrade/upgrade cycle
  verified clean (`alembic downgrade -1` → `alembic upgrade head` →
  `alembic current` confirms back at `a4f8c2d961e7 (head)`).
- No unrelated schema was touched; no production data was modified (this
  is a fresh dev database).

## 11. Security Audit

Focused audit of the whole GAP-3/4/5 diff:

- **Tenant isolation / IDOR:** every entry point validates ownership
  before any row-returning query, AND the row-returning query itself
  additionally filters on the owned `business_id` column directly (belt
  and suspenders — see §5). Verified with a real second, independently-
  owned business; cross-business reads 404 and never leak the other
  owner's session ids.
- **PII exposure:** no `ip_hash`/`device`/`referrer`/`session_token`/
  `public_token`/`customer_words`/`input_snapshot`/raw answer values in
  any new response schema — enforced by a dedicated substring scan test
  over live response bodies, not just a code-review claim.
- **Generated review / private feedback exposure:** both are shown only
  to the business owner (via `get_owned`), never to an unauthenticated
  caller (401) or another owner (404). Neither is logged anywhere — no
  `logger.*` call was added in any GAP-3/4/5 file.
- **Pagination abuse:** `page_size` is server-bounded
  (`REVIEW_INBOX_MAX_PAGE_SIZE=100`); a request above that 422s rather
  than being silently clamped (which would hide the cap from the caller)
  or accepted unbounded.
- **SQL/ORM injection:** every new query is built with SQLAlchemy Core
  parameter binding (`select(...).where(...)`), never raw/f-string SQL —
  confirmed by a diff-wide grep for `f"SELECT`/`execute(f"`/`.format(` in
  the new files (zero hits).
- **Unsafe sorting/filter fields:** the sort key is fixed
  (`submitted_at DESC, id DESC`) — never taken from client input — so
  there is no arbitrary-column-name injection or index-bypass vector via
  a sort parameter.
- **Error leakage:** no new exception handling was introduced; every
  error path raises the existing `sendlo_shared.exceptions` types
  (`NotFoundException`, `ValidationException`), handled by the same
  global handler already in place — no new surface for a stack trace to
  leak through.
- **Missing authorization / owner-admin confusion:** GAP-3/4/5 are all
  owner (creator-JWT) surfaces; none reuse or are reachable via the
  admin-service credential, and none of GAP-1/GAP-2's admin routes were
  touched this phase.
- No secrets, API keys, or credentials appear anywhere in the diff
  (verified by grep).

**No SSRF surface exists in this phase** — none of GAP-3/4/5 make any
outbound HTTP call at all (unlike GAP-1's admin→review-service proxy);
every operation here is a direct database read against review-service's
own tables.

## 12. Test Matrix

All commands run against the real Docker Compose stack (native Homebrew
Postgres/Redis temporarily stopped for the duration, exactly as in the
GAP-1/GAP-2 phase, and restarted afterward — confirmed via `brew services
list`).

| Suite | Command | Result |
|---|---|---|
| Lint/typecheck/format | n/a | No linter, formatter, or type checker is configured anywhere in this codebase (unchanged since the GAP-1/GAP-2 checkpoint) — nothing to run. |
| GAP-3 (`test_review_inbox_api.py`) | `pytest tests/test_review_inbox_api.py -q` | **20 passed** |
| GAP-4 (`test_published_questionnaire_api.py`) | `pytest tests/test_published_questionnaire_api.py -q` | **9 passed** |
| GAP-5 (`test_catalog_console_api.py`) | `pytest tests/test_catalog_console_api.py -q` | **9 passed** |
| Full review-service suite | `pytest -q` (localhost DB/redis/rabbitmq) | **403 passed, 1 failed, 1 skipped** |
| Migration cycle | `alembic downgrade -1` → `alembic upgrade head` → `alembic current` | clean, ends at `a4f8c2d961e7 (head)` |
| Boot/route registration | `TestClient` dispatch on all 4 new routes | 401 (registered, unauthenticated) vs 404 (genuinely absent write route) — confirmed for all |

**The 1 full-suite failure is pre-existing and unrelated:**
`test_catalog_service.py::test_bulk_upsert_emits_questionnaire_published_manual`
— an order-dependent flake already identified and documented in the
GAP-1/GAP-2 checkpoint (§11 there). Re-confirmed in isolation this phase:
`pytest tests/test_catalog_service.py::test_bulk_upsert_emits_questionnaire_published_manual`
→ 1 passed. No file this phase touches `catalog_service.py`'s
`upsert_catalog` path or its event-emission behavior.

admin-service and shared-lib were not touched this phase (confirmed via
`git status`), so their regression suites were not re-run — nothing in
this diff could affect them.

## 13. Real Integration Verification

Every scenario in the task's integration checklist was driven through
real services, not fabricated:

1. Seeded business/service/niche — via `tests/_rc2_helpers.py`'s
   `seed_beauty_salon`/`seed_business_ready` (GAP-3) and directly via
   `CatalogRepository` for a fresh, unpublished niche (GAP-4/5).
2. Questionnaire draft created — real `POST .../questionnaire-drafts`
   HTTP call, running the actual template AI generator (no external
   provider credentials needed in this dev environment, confirmed in the
   GAP-1/GAP-2 phase).
3. Questionnaire published — real `POST .../publish` HTTP call.
4. `GET .../questionnaire` (GAP-4) — confirmed returns exactly that
   published version.
5. Campaign used — `seed_business_ready`'s real `Campaign` row.
6. Full collector flow submitted — `tests/_rc6_helpers.py`'s `drive_full`
   drives a real session through rating → service selection → answering
   → completion → generation → copy → redirect, all through the actual
   service layer (`QuestionnaireService`, `CompletionService`,
   `ReviewGenerationService`, `HandoffService`), not stubbed.
7. Review generated — a real `GeneratedReview` row via
   `ReviewGenerationService` with a fake-but-real `ReviewGenerator`
   (`RecordingGenerator`, echoing grounded input — the same fake the
   existing RC-4/RC-6 test suites already use; only the AI *provider* is
   swapped, never the surrounding service logic).
8. Private feedback branch submitted — real
   `CompletionService.submit_private_feedback` call
   (`tests/_gap345_helpers.py::drive_to_private_feedback`, newly added
   since no existing helper drove this branch to completion).
9. Owner inbox retrieved — real `GET /api/v1/review/reviews` and
   `/feedback` HTTP calls.
10. Correct records verified — session ids, rating, generated text,
    handoff status, and selected services all asserted against what was
    actually seeded.
11. Cross-business isolation verified — a second, independently-owned
    business's data was seeded in the same test run and proven
    unreachable from the first owner's token, and vice versa.

No step was skipped and no response was fabricated; every assertion in
the three new test files runs against the real Postgres/Redis/RabbitMQ
stack via `TestClient` over the actual FastAPI app.

## 14. Frontend Compatibility

No frontend repository was modified. Confirmed via `products/Sendlo/src/
api/review.ts`'s own header comment (read, not edited) that GAP-3/4/5
currently have **zero** frontend integration — the comment explicitly
lists all three as "have NO endpoint and are intentionally absent," so
there is no existing contract assumption to reconcile or break. The
frontend follow-up required to wire these up:

- **GAP-3:** add `reviewApi.listReviews(query)` /
  `reviewApi.listFeedback(query)` calling `GET /api/v1/review/reviews`
  and `/feedback` with `business_id` (required), `campaign_id`/
  `location_id`/`rating`/`date_from`/`date_to`/`page`/`page_size`
  (optional) query params; response is the standard envelope with
  `data: ReviewInboxItem[] | FeedbackInboxItem[]` and
  `metadata: {page, page_size, total}`.
- **GAP-4:** add `reviewApi.getPublishedQuestionnaire(businessId,
  serviceId)` calling `GET /api/v1/review/businesses/{business_id}
  /services/{service_id}/questionnaire`; treat a 404 as "not published
  yet" (a legitimate state, not an error to surface as a failure toast).
- **GAP-5:** add `reviewApi.getCatalog(includeInactive?)` calling
  `GET /api/v1/review/catalog`; the returned `niche.id`/`service.id`
  values are drop-in replacements for whatever free-form `niche_id` input
  the console currently exposes — no id translation needed on the
  frontend side either.

None of this was implemented in this phase, per the explicit "do not
modify any frontend repository" instruction.

## 15. Remaining Gaps

None identified within GAP-3/4/5's own scope — every capability the task
described has a real, tested backend implementation. Two boundaries are
worth restating explicitly (not gaps, but scope limits by design):

- GAP-3's inbox is read-only, matching the task's objective ("read the
  review activity"); RC-3's own module docstring on `private_feedback.py`
  reserves "mark-viewed"/internal notes/status as a distinct, separate
  future capability, not requested by this task.
- GAP-5's catalog is read-only; niche/service authoring remains
  exclusively admin-service-proxied (GAP-1), unchanged this phase.

## 16. Final Status

**GAP-3: IMPLEMENTED**
**GAP-4: IMPLEMENTED**
**GAP-5: IMPLEMENTED**

### Files changed (review-service only)

New:
- `app/repositories/review_inbox_repository.py`
- `app/services/review_inbox_service.py`
- `app/schemas/review_inbox.py`
- `app/api/v1/console/review_inbox.py`
- `app/schemas/catalog_console.py`
- `app/api/v1/console/catalog.py`
- `alembic/versions/a4f8c2d961e7_gap3_inbox_indexes.py`
- `tests/_gap345_helpers.py`
- `tests/test_review_inbox_api.py`
- `tests/test_published_questionnaire_api.py`
- `tests/test_catalog_console_api.py`
- `docs/BACKEND_REVIEW_COLLECTOR_GAP3_GAP4_GAP5_CHECKPOINT.md` (this file)

Modified:
- `app/core/config.py` (added `review_inbox_default_page_size`,
  `review_inbox_max_page_size`)
- `.env.example` (documented the two new env vars)
- `app/api/deps.py` (added `get_review_inbox_service`)
- `app/api/router.py` (mounted the two new console routers)
- `app/repositories/catalog_repository.py` (added `list_all_niches`)
- `app/repositories/generated_review_repository.py` (added
  `list_current_for_sessions`)
- `app/repositories/review_handoff_repository.py` (added
  `list_for_sessions`)
- `app/repositories/session_questionnaire_repository.py` (added
  `list_selected_services_for_sessions`)
- `app/services/catalog_service.py` (added
  `list_catalog_for_console`)
- `app/services/questionnaire_draft_service.py` (added
  `get_owner_published`)
- `app/schemas/questionnaire_draft.py` (added
  `PublishedQuestionnaireResponse` + `published_response_from_version`)
- `app/api/v1/console/questionnaire_drafts.py` (added the
  `GET .../questionnaire` route)

Also updated: `docs/REVIEW_ADMIN_GAP_CONTRACT_BACKEND.md` (cross-reference
section added, no other content changed).

### Migrations
`a4f8c2d961e7_gap3_inbox_indexes.py` — two additive composite indexes,
applied and downgrade/upgrade-cycle verified against the real Docker
Postgres.

### Permissions / role grants
None — GAP-3/4/5 are creator-JWT (business owner) surfaces, not admin
RBAC; no new permission codes or role grants were needed or added.

### Proxy routes
N/A this phase (no new admin-service proxying) —
`GET /api/v1/review/reviews`, `GET /api/v1/review/feedback`,
`GET /api/v1/review/businesses/{business_id}/services/{service_id}
/questionnaire`, and `GET /api/v1/review/catalog` are all direct
review-service console routes.

### Tests
38 new tests (20 + 9 + 9), all passing against the real Docker stack.
Full review-service regression: 403 passed / 1 pre-existing unrelated
flake (confirmed passes in isolation) / 1 skipped.

### Remaining limitations
None within this phase's scope (§15).

### Frontend follow-up required
Wiring the three new endpoints into `products/Sendlo`'s owner console
(§14) — not performed this phase, as instructed.

**STOPPING HERE per instruction — not proceeding to GAP-6/GAP-7/GAP-8
without further direction.**
