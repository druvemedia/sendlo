# Review Collector — Rating-Gating Removal: Change Plan (D3)

| | |
|---|---|
| Date | 2026-11-23 |
| Status | **PLAN ONLY — not implemented. Needs owner approval before any change.** |
| Owner decision | D3 (2026-11-23): remove rating-based review gating; give every customer equal access to the genuine Google review link whatever their rating; stop recommending gating in the Action Center; pause AI-generated customer review text pending compliance review |
| Repos read | backend `review-service`, `shared-lib` (`main` @ `ef253f5`); `druvemedia/sendlo-collector` `main` @ `e9d7683` (read-only clone); `sendlo-frontend` `main` @ `043d23a`; `sendlo-mobile` `main` @ `cee254d` |
| Already done in GMB-AUTOFIX-P1 | The GMB audit and Action Center no longer recommend the Review Collector, and their review-request wording no longer says "happy/satisfied customers" (§6) |

## 1. Current behaviour (verified in code)

| Step | Where | 4–5★ (`GOOGLE`) | 1–3★ (`PRIVATE`) |
|---|---|---|---|
| Rating | `POST /r/{t}/rating` → `collector_service.py:133`, `route = GOOGLE if rating >= GOOGLE_ROUTE_MIN_RATING (4)` | `google_review_url` returned | `google_review_url` = **null** (`collector_service.py:149`, `api/v1/public/collector.py:110`) |
| Customer app | `sendlo-collector/app/r/[token]/page.tsx:92` | → `services` → `questions` → `your-words` → `review` → done | → `feedback` → done ("Thanks for the honest feedback") |
| Services + questionnaire | `questionnaire_service.py:147` | allowed | 409 "did not qualify" |
| Customer's own words | `completion_service.py:222` | allowed | 409 "did not qualify for a public review" |
| **AI-drafted review** | `review_generation_service.py:164`; prompt `services/ai/prompts.py` | AI writes a first-person review from rating, services, answers, own words **and business context** (name, category, location, areas) | 409 |
| Copy + Google redirect | `review_handoff_service.py:116` (requires a SUCCEEDED generation) | allowed | 409 |
| Private feedback | `completion_service.py:156` | 409 | allowed |
| Event | `review.rating_selected` (`shared-lib` `ReviewRatingSelectedEvent`, `route: GOOGLE|PRIVATE`) | | |
| Owner analytics | `analytics_repository.py:118-119` (`rated_positive`/`rated_negative` counted by route); label "Rated 4-5 (Google route)" | | |

**Policy conflict.** Google's Maps user-contributed content policy says merchants must not "discourage or prohibit
negative reviews, or selectively solicit positive reviews from customers". It also says they must not request
"that specific content be included", or solicit content that does not represent a genuine experience
(https://support.google.com/contributionpolicy/answer/7400114).

The current flow breaks the first rule directly: only 4–5★ customers ever see the Google link. The AI-drafted
review, which injects business context and is driven by a business-defined questionnaire, is the compliance-review
item D3 pauses.

## 2. Target behaviour

1. After the rating — or with no rating step at all, see decision RC-D1 — **every** customer sees the same screen,
   with the same two options at equal prominence:
   - **"Write a review on Google"**: the business's genuine Google review link. Sendlo writes nothing and submits
     nothing.
   - **"Send private feedback to the business"**: optional, available to every customer.
2. **No rating threshold changes what a customer can do.** `GOOGLE_ROUTE_MIN_RATING` no longer controls access.
3. **AI-drafted customer review text is paused** behind a flag (default off). While it is paused, the
   services/questionnaire/own-words/review/copy steps are not offered. The redirect is still recorded as a handoff,
   without any text.
4. Owner-facing copy (web console, mobile, analytics labels) no longer describes a "Google route" for 4–5★ or says
   1–3★ feedback "stays private".

## 3. Scoped changes (proposed)

### RC-C1 — review-service (backend)

| Change | Files | Contract impact |
|---|---|---|
| `submit_rating`: always return `google_review_url` (when one is configured), whatever the rating | `collector_service.py:149`, `api/v1/public/collector.py:110`, `schemas/public.py:62-63,89-90` | Additive (a value that was null is now present). The field doc changes from "only when route == GOOGLE" to "always, when configured" |
| `route` kept and still computed from the rating, documented as a **rating bucket for analytics only, never access** | `models/enums.py:61,138` (comment), `schemas/public.py` | Value unchanged, so analytics history stays comparable. Removing it would break the event and client contracts (AGENTS.md §3) |
| Private feedback allowed from any rating | `completion_service.py:156` (drop the PRIVATE-only guard; keep "rate first") | Relaxes a 409 |
| New setting `REVIEW_AI_GENERATION_ENABLED` (default **false**). When false, `POST/GET …/review`, `…/regenerate`, `PUT …/review/text`, `…/review/copy`, the services/questionnaire endpoints and `POST …/words` return 409 `REVIEW_GENERATION_PAUSED`, and `GET /r/{t}` advertises `ai_review_enabled: false` (additive) | `core/config.py`, `review_generation_service.py`, `review_handoff_service.py`, `questionnaire_service.py`, `completion_service.py`, `api/v1/public/*` | New 409 code; additive field |
| `POST …/review/redirect`: record the handoff with no generated text required while generation is paused (`source = DIRECT`) | `review_handoff_service.py:116+`, `models/review_handoff.py` (existing nullable columns. **Check whether a migration is needed** for a `DIRECT` source value) | Relaxes a 409; may need an additive migration |
| Event `review.rating_selected`: add `google_link_offered: bool` (additive, `event_version` bump); `route` meaning documented as a rating bucket | `shared-lib/.../events.py:920-935`, publisher | Additive. Consumers (analytics raw events) tolerate extra fields |
| Analytics label "Rated 4-5 (Google route)" → "Rated 4–5★"; the route counts become rating-bucket counts (same numbers) | `services/analytics_service.py:47` | Copy only |

**Unchanged:** campaigns, QR/links, locations, business images, owner inbox, retention worker, admin purge, the
account-deletion saga, rate limits, session tokens, the outbox. Stored sessions, generated reviews and handoffs are
not modified or deleted (retention policy unchanged).

### RC-C2 — customer app (`druvemedia/sendlo-collector`)

- `app/r/[token]/page.tsx:90-100`: after the rating, always go to one new `next` step (or reuse `done`) showing both
  options. Remove the G/P branch hint.
- `services`, `questions`, `your-words`, `review` pages: unreachable while `ai_review_enabled` is false. Keep the
  code for a possible compliant redesign.
- `done/page.tsx:61-72`: one thank-you message for everyone, with no "honest feedback" vs "your review is ready"
  split.
- `feedback/page.tsx`: reachable from any rating.
- e2e (`e2e/collector.spec.ts`, `reviewApiMock.ts`) and component tests updated.

### RC-C3 — owner console copy (web + mobile)

| Repo | Location | Change |
|---|---|---|
| sendlo-frontend | `components/reviews/review-inbox-panel.tsx:195,210` | Drop "rates 4-5 stars" / "1-3 stars stays private" |
| sendlo-frontend | `components/reviews/analytics-panels.tsx:68,152` | "Rated 4–5★" stays as a rating statistic; nothing implies a Google route |
| sendlo-frontend | `location-form.tsx:102`, `campaign-form.tsx:114` (Google review URL hints) | None needed — already rating-neutral (checked) |
| sendlo-mobile | `services/review-collector.ts:30,58`, `app/review-collector.tsx:120`, `app/(tabs)/results.tsx:244` | Same wording fixes |

### RC-C4 — GMB audit follow-ups

- **Audit AI narrative (prompt `audit-7`).** Add a droppable statement rule (`selective_review_request`), plus a
  prompt rule, so the remote AI never advises asking only happy or satisfied customers. Bump the prompt to
  `audit-8`. Production uses `GMB_AUDIT_AI_PROVIDER=remote`. Until this ships, the risk is only lowered: the
  narrative cites findings whose fixed text now says "each customer".
- **After RC-C1 and RC-C2 ship** (owner decision): re-attach `REVIEW_COLLECTOR` to REV_001/003/004/005 by removing
  it from `SUSPENDED_SENDLO_ACTIONS` and the web `ACTION_TARGETS` note.

## 4. Compliance review items (for legal/owner, before AI drafting can return)

1. **AI-drafted reviews in the customer's name.** The prompt writes a first-person review from structured answers
   and the customer's own words. Is a customer-approved AI draft "genuine experience"?
2. **Business context in the prompt.** The business name, category, location and areas are passed to the model;
   the model is told not to claim them as experience. This is the business shaping what the review says, close to
   "request that specific content be included".
3. **The business-defined questionnaire per service** steers what the review covers. Same concern.
4. **Rating-specific UI after the change.** Even with equal links, the screen must not encourage low raters
   towards private feedback over Google, for example through ordering or emphasis.

## 5. Tests to add or change

- review-service:
  - rating 1, 3, 4 and 5 → identical `google_review_url`;
  - private feedback allowed at 5★ and 1★;
  - generation endpoints → 409 `REVIEW_GENERATION_PAUSED` when the flag is off, and unchanged behaviour when on;
  - redirect without generation records one handoff (idempotent);
  - event carries `google_link_offered: true` for every rating;
  - analytics counts unchanged.
- Existing tests that assert PRIVATE-route 409s and a null URL for low ratings (about 31 test files reference
  route) will be updated deliberately, not deleted.
- sendlo-collector: e2e for both rating groups reaching the same screen; a11y.
- Web and mobile: copy assertions.

## 6. Delivery and rollback

- Order:
  1. RC-C1 (backend, flag default off; access equality is not behind a flag);
  2. RC-C2 (customer app);
  3. RC-C3 (copy);
  4. RC-C4.
- Each step is verified on its own, with integration tests for every changed public endpoint.
- RC-C1's equal-link change is a deliberate behaviour change and is **not** flag-gated, since the owner decided it
  unconditionally. Rollback means reverting the commit; there is no data migration to undo, except the possible
  additive `source` value.
- AI drafting stays paused (flag off) until §4 is resolved.

## 7. Out of scope here

Any other Review Collector behaviour: campaigns, QR codes, the owner inbox, retention, niches/questionnaire
authoring in the admin console, pricing and limits.
