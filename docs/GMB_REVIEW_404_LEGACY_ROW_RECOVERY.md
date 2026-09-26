# GMB review-404: recovering pre-fix `PUBLISH_FAILED` rows

**Audience:** an operator preparing the post-deploy check of the review-404 fix.
**Scope:** documentation only. Nothing here is to be run before the fix is deployed, and none of it mutates data.

## What the legacy rows are

Before the review-404 fix, a Google `404` on `reviews.get` made an automation attempt end like this, repeatedly, until the automation cap (`GMB_REPLY_AUTOMATION_MAX_ATTEMPTS_PER_REVIEW`, default 3) was used up:

| Column | Value |
|---|---|
| `origin` | `AUTOMATION` |
| `status` | `SUCCEEDED` (the AI reply was generated) |
| `workflow_status` | `PUBLISH_FAILED` |
| `hold_reason` | `PUBLISH_FAILED` (generic) |
| `approved_by` | `AUTOMATION_RULE`, with `approved_text` set |
| `publish_error` | starts with `Google resource not found (404) for` (the old, URL-bearing message) |

They are **not** in the new review-404 states (`GOOGLE_REVIEW_READ_NOT_FOUND`, ...), so the new bounded automatic recovery does not apply to them by itself. After deployment the scanner simply ignores them (their attempt cap is used up), which stops the old churn.

## 1. Identify them (read-only)

Run against the GMB schema. It returns internal ids and booleans only, never the Google URL, review text or reply text.

```sql
SELECT r.id                                   AS gmb_review_id,
       a.attempt,
       a.created_at,
       (a.publish_error LIKE '%/reply:%')     AS write_endpoint_404,  -- false = the read (GET) 404'd
       (r.google_reply_comment IS NOT NULL)   AS google_already_has_reply,
       r.last_synced_at
FROM gmb.gmb_reply_generation_attempts a
JOIN gmb.gmb_reviews r ON r.id = a.gmb_review_id
WHERE a.is_current
  AND a.origin = 'AUTOMATION'
  AND a.workflow_status = 'PUBLISH_FAILED'
  AND a.hold_reason = 'PUBLISH_FAILED'
  AND a.publish_error LIKE 'Google resource not found (404) for%'
ORDER BY a.created_at;
```

Rows with `google_already_has_reply = true` need nothing: the review is already answered and automation excludes it.

## 2. Supported recovery: the owner's existing "Retry publish"

There is a supported route and **no new endpoint or data change is needed**: `POST /gmb/reviews/{review_id}/reply/publish` (the "Retry publish" action the frontend already offers for `PUBLISH_FAILED`). It is authorised as the review's owning user, so the business owner performs it. Do not perform it on their behalf with borrowed credentials.

Do this only **after** the fix is deployed (so a repeat 404 is handled safely) and only once per review, then observe the result.

What the route does with a legacy row (each point is covered by `tests/test_gmb_review_404_publish.py::test_legacy_rows_are_excluded_from_the_scanner_and_recover_through_the_owner_publish_route` and `...::test_legacy_row_recovery_still_runs_the_google_reply_conflict_check`):

* **Reuses the approved text.** No AI call, no new attempt row. If the reply write 404s it gets one immediate retry (short pause, re-read of the review, same text) before falling back to the sync-driven ladder. A successful recovery also clears the stale `hold_reason=PUBLISH_FAILED`.
* **Re-runs the current Google checks first.** It reads the review from Google and only writes if Google has no reply. A different reply already on Google becomes `CONFLICT` and is never overwritten.
* **Preserves provenance.** `origin` stays `AUTOMATION` and `approved_by` stays `AUTOMATION_RULE`. On success `published_text` and `published_at` are set.
* **No duplicate review.** It acts on the existing review row only.
* **Consent.** It is an explicit owner action, so it does not depend on automation consent (which governs only unattended publishing). An owner who wants to change the wording first can edit and re-approve the reply, which makes it owner-approved.

Possible outcomes:

| Outcome | Meaning | Next step |
|---|---|---|
| `200`, `workflow_status: PUBLISHED` | Recovered | none |
| `409` `CONFLICT` | Google already has a different reply | none; leave Google's reply in place |
| `502`, `errors[0].code = GOOGLE_REVIEW_NOT_FOUND` | Google still cannot resolve the review | the attempt now carries `hold_reason` `GOOGLE_REVIEW_READ_NOT_FOUND` / `..._REPLY_NOT_FOUND`. Automation then re-publishes the same text (no AI) after a later successful review sync: once for a read 404, up to three times for a reply-write 404. Otherwise the owner can reply directly on Google; the next sync records it and the review leaves the candidate set. |

## 3. What not to do

* No direct SQL `UPDATE`/`DELETE` on attempts or reviews. Attempt rows count toward the cap and carry provenance.
* Do not raise `GMB_REPLY_AUTOMATION_MAX_ATTEMPTS_PER_REVIEW` to "let them retry". That would regenerate AI replies for reviews Google is 404ing.
* Do not delete and re-sync the review to reset state.

## 4. Is a follow-up needed?

No safe path is missing: the three known rows are recoverable through the supported owner route above. The one limitation is that recovery of a legacy row needs one deliberate owner action; nothing converts legacy rows automatically. That is intentional: it avoids an unreviewed data migration. If many legacy rows ever accumulate, a reviewed one-off conversion to the new hold state would be the follow-up; it is not proposed now.
