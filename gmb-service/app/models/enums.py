"""Enum types for gmb-service's models."""

from enum import Enum


class AutomationStatus(str, Enum):
    """Whether AI review-reply automation is active for a location.

    Just a kill switch at this phase — the AUTO/APPROVAL/DISABLED mode
    distinction from the approved architecture is a Phase 5+ concern (it
    only matters once AI generation exists); for now a location's
    automation is either on or off.
    """

    AUTOMATION_ENABLED = "AUTOMATION_ENABLED"
    AUTOMATION_DISABLED = "AUTOMATION_DISABLED"


class GmbReplyMode(str, Enum):
    """GMB-9D: `GmbAutomationSettings.reply_mode` — the future authority for
    whether/how a location's reviews may be replied to automatically. A
    plain string column, not a native Postgres enum (same reasoning as
    `GmbReplyWorkflowStatus`/`GmbReplyOrigin`): a later phase is expected
    to add another mode (e.g. a broader rating range), and a plain string
    needs no `ALTER TYPE ... ADD VALUE` migration to gain one.

    Deliberately separate from `AutomationStatus` above (kept unchanged for
    backward compatibility — nothing existing reads `reply_mode` yet).
    `AutomationStatus` is a coarse kill switch; `reply_mode` is the
    explicit, three-way distinction GMB-9D's audit called for:

    - `DISABLED` — automation must not run for this location, full stop.
    - `APPROVAL_REQUIRED` — the location's product default; AI may draft a
      reply (already true today via the plain manual flow), but nothing
      may EVER be auto-approved or auto-published for it. This is NOT
      consent — see `GmbReplyAutomationConsent`'s own docstring for why a
      historically `AUTOMATION_ENABLED` row is backfilled to exactly this
      value, never to `AUTO_4_5`.
    - `AUTO_4_5` — automatic 4-5 star reply/publish MAY be eligible, and
      even then only when an ACTIVE `GmbReplyAutomationConsent` row also
      exists for the location (see that model's `is_active` for the exact
      rule) — `reply_mode` alone is never sufficient authorization; the two
      are meant to be kept in lockstep by `GmbReplyConsentService.grant`/
      `.revoke`, the ONLY code that may ever set this value to `AUTO_4_5`.

    No automation worker, scanner, or automatic generation/publish exists
    yet in this phase — see `GmbReplyConsentService`'s own module docstring.
    """

    DISABLED = "DISABLED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    AUTO_4_5 = "AUTO_4_5"


class ReviewSyncStatus(str, Enum):
    """Outcome of a location's most recent review-sync attempt (Phase 2).

    A small, stable, Sendlo-owned set — modeled as a native Postgres enum,
    unlike `GmbReview.reply_state` (see that model's docstring for why
    that one is a plain string instead).
    """

    PENDING = "PENDING"  # never synced yet
    OK = "OK"  # every page fetched successfully
    PARTIAL = "PARTIAL"  # at least one page synced before a later page failed
    FAILED = "FAILED"  # failed before any page synced this attempt


class GmbProfileSyncStatus(str, Enum):
    """Outcome of a location's most recent Google profile-sync attempt
    (GMB-2 — `locations.get`, triggered at enable-time; see
    `location_service.py`).

    A small, stable, Sendlo-owned set — modeled as a native Postgres enum,
    same reasoning as `ReviewSyncStatus`. No `PARTIAL` state: unlike
    review-sync (which pages through many reviews per attempt), a profile
    sync is exactly one Google request per attempt — it either fully
    succeeds or fully fails, nothing in between.

    `EXPIRED` (GMB-2 compliance fix): Google's Business Profile API
    Content policy caps how long fetched Content may be stored — see
    `GmbLocation`'s module docstring's "Google Business Profile API
    Content retention" section. Once a location's `google_content_expires_at`
    passes with no successful re-sync, its cached Google-derived fields
    (and, per the locked policy decision, its Google resource
    identifiers) are cleared and this status is set — distinct from
    `FAILED` (a recent attempt errored, but the PREVIOUSLY-fetched
    content may still be within its valid window) and from `PENDING`
    (never attempted at all).
    """

    PENDING = "PENDING"  # never attempted yet
    OK = "OK"  # the most recent attempt succeeded and content is still within its retention window
    FAILED = "FAILED"  # the most recent attempt failed — see profile_sync_error
    EXPIRED = "EXPIRED"  # cached Google Content exceeded its 30-day retention window and was cleared


class GmbReplyGenerationStatus(str, Enum):
    """Outcome of one AI reply-generation attempt (AI-COMMON-3).

    A small, stable, Sendlo-owned set — modeled as a native Postgres enum,
    same reasoning as `ReviewSyncStatus` (contrast `GmbReview.reply_state`,
    which is Google's own growing enum and stays a plain string).
    """

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GmbReplyWorkflowStatus(str, Enum):
    """GMB-4: the business owner's workflow state for the CURRENT reply
    draft on one review — entirely separate from `GmbReplyGenerationStatus`
    above (the AI PROVIDER's own success/failure outcome for one attempt)
    and from `GmbReview.google_reply_state` (what GOOGLE reports about an
    already-published reply). Only ever set on a `SUCCEEDED` attempt (a
    `FAILED` attempt has no text to have a workflow state for, so its
    column stays NULL).

    Stored as a plain string column (see `GmbReplyGenerationAttempt
    .workflow_status`), not a native Postgres enum — same reasoning as
    `GmbReview.reply_state`: this set was always expected to grow (GMB-6+
    may add e.g. REJECTED/SUPERSEDED), and a native enum would need an
    `ALTER TYPE ... ADD VALUE` migration for every one of those; a plain
    string needs none — exactly how GMB-5 added its three states below
    with no enum migration.

    GENERATED -> EDITED (owner explicitly changes the text) -> APPROVED
    (owner explicitly approves the current text) -> PUBLISHED (GMB-5
    confirmed Google's own state matches `approved_text` exactly — never
    set on a bare HTTP 200 alone) or PUBLISH_FAILED (a publish attempt
    failed; retryable) or CONFLICT (Google already carries a DIFFERENT
    reply GMB-5 refused to silently overwrite; requires the owner's own
    `edit()` + re-`approve()` to resolve, same as leaving APPROVED always
    has). Editing an APPROVED (or PUBLISHED/PUBLISH_FAILED/CONFLICT) draft
    moves it back to EDITED — the owner's own edit action IS the required
    explicit transition, never an implicit side effect of anything else
    (see `GmbReplyGenerationService.edit`); an AI regeneration is never
    allowed to make that transition silently (see
    `GmbReplyGenerationService._run_generation`'s approved-draft guard,
    which also blocks regeneration once PUBLISHED/PUBLISH_FAILED/CONFLICT
    — see that guard's own docstring).
    """

    GENERATED = "GENERATED"
    EDITED = "EDITED"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    CONFLICT = "CONFLICT"


class GmbReplyOrigin(str, Enum):
    """GMB-9C: who/what created a `GmbReplyGenerationAttempt` row — a
    plain string column (`origin`), not a native Postgres enum, same
    reasoning as `GmbReplyWorkflowStatus`: an automation phase is expected
    to add a value here later, and a plain string needs no
    `ALTER TYPE ... ADD VALUE` migration to gain one.

    Every attempt this codebase creates today is `OWNER` — a business
    owner (via `GmbReplyGenerationService.generate`/`.regenerate`, the
    only way an attempt is ever created) triggered it themselves.
    `AUTOMATION` exists only so the schema is ready for that later phase;
    no code path in this phase ever creates one.
    """

    OWNER = "OWNER"
    AUTOMATION = "AUTOMATION"


class GmbReplyApprovedBy(str, Enum):
    """GMB-9C: who/what approved a `GmbReplyGenerationAttempt`'s current
    text — a plain string column (`approved_by`), same reasoning as
    `GmbReplyOrigin`. `NULL` (no Python value — see that column's own
    docstring) means the attempt has never been approved. `OWNER` is set
    only by `GmbReplyGenerationService.approve`, the business owner's own
    explicit action. `AUTOMATION_RULE` exists only so the schema is ready
    for a later automation phase; no code path in this phase ever sets it.
    """

    OWNER = "OWNER"
    AUTOMATION_RULE = "AUTOMATION_RULE"


class GmbReviewNotFoundHold(str, Enum):
    """`GmbReplyGenerationAttempt.hold_reason` values written when Google
    answers a review-resource request with HTTP 404. Plain strings on a
    plain `String(64)` column (see that column's docstring) — no migration.

    A 404 on `reviews.get` / `reviews.updateReply` is NOT proof the review
    is gone: production showed reviews that the LATEST review-sync returned
    but whose exact resource 404'd on GET, and one that 404'd on
    `updateReply` after GET succeeded. So none of these values mean
    "deleted" — they mean "Google would not resolve this review resource
    right now" and never trigger deletion, a retention change or a new AI
    generation. The `workflow_status` stays `PUBLISH_FAILED` (unchanged
    owner-facing contract); this is layered on top of it.

    - `READ`  — `reviews.get` (the pre-publish read) returned 404.
    - `REPLY` — `reviews.updateReply` returned 404 after the read succeeded
      (the "P2" case: Google lists the review and lets Sendlo read it, but
      refuses the reply write).
    - `REPLY_RETRY_1` / `REPLY_RETRY_2` — the P2 chain's first / second
      recovery publish also failed with a review 404 (on the read OR the
      write); a rung further along the SAME ladder.
    - `PERSISTENT` — the ladder is exhausted. Final for automation; only the
      owner's manual publish can act on it.
    - `REJECTED` — Google reports the approved reply as REJECTED / carrying a
      `policyViolation` (seen while recovering a write 404: either the reply
      that landed, or the retried write's response). Same text again would be
      rejected again, so it is never retried and never regenerated by
      automation — an owner-action state. Not a 404 value, but part of this
      publish-recovery family so the scanner/pre-check exclusions apply.

    The recovery LADDER (`next_review_404_hold`), all on the SAME approved
    attempt — never an AI call, never a new attempt row:

        READ  -> (1 recovery) -> PERSISTENT                  (P1, unchanged)
        REPLY -> RETRY_1 -> RETRY_2 -> PERSISTENT            (P2: 3 recoveries)

    Every failed AUTOMATION recovery run moves exactly one rung forward,
    whichever call 404'd, so a chain that mixes read and write 404s stays
    bounded (no ping-pong). A manual owner retry never moves it.

    Every non-`PERSISTENT` value is RECOVERABLE: once a LATER successful
    review sync has returned the review (`last_synced_at` past the failed
    publish — a P2 failure additionally requests that sync immediately), the
    scanner re-runs the publish of the SAME approved attempt: fresh GET first
    (so a reply that already landed is recognised, never re-written), then
    the same approved text.
    """

    READ = "GOOGLE_REVIEW_READ_NOT_FOUND"
    REPLY = "GOOGLE_REVIEW_REPLY_NOT_FOUND"
    REPLY_RETRY_1 = "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_1"
    REPLY_RETRY_2 = "GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_2"
    PERSISTENT = "GOOGLE_REVIEW_NOT_FOUND_PERSISTENT"
    REJECTED = "GOOGLE_REPLY_REJECTED"


REVIEW_404_RECOVERABLE_HOLDS = frozenset(
    {
        GmbReviewNotFoundHold.READ.value,
        GmbReviewNotFoundHold.REPLY.value,
        GmbReviewNotFoundHold.REPLY_RETRY_1.value,
        GmbReviewNotFoundHold.REPLY_RETRY_2.value,
    }
)
# Every publish-recovery hold; the non-recoverable members (PERSISTENT, REJECTED)
# are excluded from automation entirely.
REVIEW_404_HOLDS = REVIEW_404_RECOVERABLE_HOLDS | {
    GmbReviewNotFoundHold.PERSISTENT.value,
    GmbReviewNotFoundHold.REJECTED.value,
}

_REVIEW_404_NEXT_RUNG = {
    GmbReviewNotFoundHold.READ.value: GmbReviewNotFoundHold.PERSISTENT.value,
    GmbReviewNotFoundHold.REPLY.value: GmbReviewNotFoundHold.REPLY_RETRY_1.value,
    GmbReviewNotFoundHold.REPLY_RETRY_1.value: GmbReviewNotFoundHold.REPLY_RETRY_2.value,
    GmbReviewNotFoundHold.REPLY_RETRY_2.value: GmbReviewNotFoundHold.PERSISTENT.value,
}
# Failed recovery runs already spent when the attempt sits on each rung
# (`READ`/`REPLY` = 0: the initial failure only). Used for structured logs.
_REVIEW_404_RECOVERIES_SPENT = {
    GmbReviewNotFoundHold.READ.value: 0,
    GmbReviewNotFoundHold.REPLY.value: 0,
    GmbReviewNotFoundHold.REPLY_RETRY_1.value: 1,
    GmbReviewNotFoundHold.REPLY_RETRY_2.value: 2,
}


def next_review_404_hold(hold: str) -> str:
    """The rung after `hold` once an automation recovery run fails again."""
    return _REVIEW_404_NEXT_RUNG[hold]


def review_404_recoveries_spent(hold: str | None) -> int:
    return _REVIEW_404_RECOVERIES_SPENT.get(hold or "", 0)


class GmbPostType(str, Enum):
    """Google Business Profile post categories generation supports
    (AI-COMMON-4). A deliberately small, closed set of the three
    long-standing GBP post categories — Sendlo's own operational
    taxonomy for the GENERATION contract.

    GMB-6 verified this mapping against Google's current LocalPost
    reference docs (`accounts.locations.localPosts`, legacy My Business
    API v4) while adding publishing: Google's `topicType` enum is
    `STANDARD`/`EVENT`/`OFFER`/`ALERT`. Per-topic-type structured
    requirements (corrected in GMB-6 FIX-A — an earlier revision of this
    docstring incorrectly claimed EVENT and OFFER share the identical
    `LocalPostEvent.schedule` requirement):
      - `EVENT` requires an `event` (`LocalPostEvent`) object carrying
        `title` and `schedule` (start/end date AND time).
      - `OFFER` uses an `offer` (`LocalPostOffer`) object —
        `couponCode`/`redeemOnlineUrl`/`termsConditions`.
      - Any topic type's `callToAction` needs a structured
        `actionType` (an enum: BOOK/ORDER/SHOP/LEARN_MORE/SIGN_UP/CALL)
        plus optionally a `url`.
    Sendlo's current architecture captures NONE of the OFFER/EVENT
    structured data: `offer_details`/`event_details` are free-text prompt
    hints only (see `app/services/ai/post_input.py`), never parsed into
    dates/coupon codes/URLs. Fabricating any of this to satisfy Google's
    requirement would violate the explicit "never fabricate dates/offers"
    policy, so GMB-6's publishing only ever maps `UPDATE` -> Google's
    `STANDARD` topicType; `OFFER`/`EVENT` remain generable/editable/
    approvable but are REJECTED at publish time with a controlled
    validation error (see `GmbPostPublishingService.publish`) — a
    deliberate, documented scope boundary, not a bug. `ALERT` is not
    exposed to owners at all (not one of Sendlo's three post types).

    GMB-8 adds OWNER-INPUT-ONLY structured `callToAction` support for
    `UPDATE` posts specifically — see `GmbPostCtaActionType`'s own
    docstring. `cta_text` remains free display text, entirely independent
    of the structured `cta_action_type`/`cta_url` fields GMB-8 adds; it is
    never parsed into, and never used as a fallback for, either of them.
    """

    UPDATE = "UPDATE"
    OFFER = "OFFER"
    EVENT = "EVENT"


class GmbPostGenerationStatus(str, Enum):
    """Outcome of one AI post-generation attempt (AI-COMMON-4). Same
    reasoning as `GmbReplyGenerationStatus`."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GmbPostImageStatus(str, Enum):
    """GMB-10D: lifecycle of a post attempt's AI-generated thumbnail.
    Stored as a PLAIN STRING (not a native Postgres enum) — same growth
    reasoning as `GmbPostWorkflowStatus`. `NULL` on the column means "a row
    from before GMB-10D": image generation was never considered for it, and
    it is never retroactively classified.

      - `SKIPPED`   generation was not attempted (feature off, or no
                    image-capable provider configured); reason in
                    `image_error_kind`.
      - `PENDING`   committed just BEFORE the provider call, so a crash
                    mid-generation is visible and retryable.
      - `SUCCEEDED` a validated thumbnail is stored at `image_object_key`.
      - `FAILED`    generation/validation/storage failed; the post text is
                    unaffected and remains fully usable.
      - `EXPIRED`   the stored object was removed by the retention sweep
                    (`GMB_POST_IMAGE_RETENTION_DAYS`); can be regenerated.
    """

    SKIPPED = "SKIPPED"
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class GmbPostWorkflowStatus(str, Enum):
    """GMB-6: the business owner's workflow state for one Google Business
    Profile post draft — entirely separate from `GmbPostGenerationStatus`
    above (the AI PROVIDER's own success/failure outcome for the
    generation attempt) and from Google's OWN `LocalPostState` (LIVE/
    REJECTED/PROCESSING/etc. — what GOOGLE reports about an already-
    created post). Only ever set on a `SUCCEEDED` generation attempt.

    Stored as a plain string column (see
    `GmbPostGenerationAttempt.workflow_status`), not a native Postgres
    enum — same reasoning as `GmbReplyWorkflowStatus`: no `ALTER TYPE ...
    ADD VALUE` migration needed if a future phase adds more states.

    GENERATED -> EDITED (owner explicitly changes the draft) -> APPROVED
    (owner explicitly approves the current content, including every
    structured field publishing will use — see
    `GmbPostPublishingService.approve`) -> PUBLISHED (Google's own
    returned state confirms the post was created and not rejected) or one
    of two DISTINCT failure states (GMB-6 FIX-A):

    - `PUBLISH_FAILED`: a DEFINITIVE outcome — Google explicitly rejected
      the request (403/404/429, a classified validation/policy rejection,
      or a 401 that still failed after exactly one refresh+retry), OR
      Google confirmed a real LocalPost was created but with content that
      doesn't match what was approved (state=REJECTED, or its returned
      `summary` differs — the resource id is still persisted in this
      case, so a retry safely reconciles against it rather than creating
      a duplicate). Safe to retry via the normal publish endpoint.
    - `PUBLISH_UNKNOWN`: an AMBIGUOUS outcome — `create_local_post` was
      attempted, no definitive Google rejection was established, Sendlo
      does NOT possess a returned Google post resource id, and Google may
      have applied the write anyway before the failure (timeout, network
      disconnect, an unclassified 5xx, or a malformed 200 body). THE
      PRIMARY DUPLICATE-PREVENTION INVARIANT: the normal publish endpoint
      MUST reject a current `PUBLISH_UNKNOWN` attempt outright — it is
      never silently downgraded to `PUBLISH_FAILED` merely to make it
      retryable, because retrying would risk a second, duplicate Google
      post. The owner's own explicit `edit()` call (never an automatic
      process) is the only recovery path — see
      `GmbPostPublishingService.publish`'s own docstring for why no safe
      automated reconciliation exists for this case, and the accepted,
      documented risk of an orphaned Google post that choice carries.

    No `CONFLICT` state: unlike a review's single reply slot, a Local
    Post is a brand-new independent Google resource each time — once a
    Google post resource ID is persisted, reconciliation is a direct
    GET-and-compare, not a "who owns this slot" question (see
    `GmbPostPublishingService.publish`'s own docstring). Editing an
    APPROVED/PUBLISHED/PUBLISH_FAILED/PUBLISH_UNKNOWN draft moves it back
    to EDITED — the owner's own edit action IS the required explicit
    transition, never an implicit side effect of anything else; an
    AI-generated draft is never auto-approved or auto-published.
    """

    GENERATED = "GENERATED"
    EDITED = "EDITED"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    PUBLISH_UNKNOWN = "PUBLISH_UNKNOWN"
    # GMB-12H-1: the owner explicitly deleted the live post from Google
    # (`DELETE /gmb/posts/{id}/google`; a Google 404 counts as deleted). The
    # resource id is cleared. `approve()`/`publish()` reject it; `edit()` is
    # still allowed and leads to a NEW Google post on the next publish.
    UNPUBLISHED = "UNPUBLISHED"
    # POST-MGMT-2: the owner set an unpublished post aside (`discard`). The row is
    # kept; `restore` returns it to GENERATED/EDITED. Never reached from a post that
    # is or was live on Google (PUBLISHED/UNPUBLISHED) or whose outcome is unknown.
    DISCARDED = "DISCARDED"


class GmbPostGoogleAction(str, Enum):
    """GMB-12H-1: an owner action against an already-created Google Local
    Post, recorded in the append-only `gmb_post_google_actions` audit table."""

    GOOGLE_UPDATE = "GOOGLE_UPDATE"
    GOOGLE_DELETE = "GOOGLE_DELETE"
    # GMB-12I-1: owner-triggered resolution of a PUBLISH_UNKNOWN post.
    VERIFY_PUBLICATION = "VERIFY_PUBLICATION"
    MARK_NOT_PUBLISHED = "MARK_NOT_PUBLISHED"


class GmbPostGoogleActionOutcome(str, Enum):
    """GMB-12H-1: one audit row per stage. `REQUESTED` is committed before
    Google is called; exactly one of `SUCCEEDED`/`FAILED` follows when the
    outcome is known (a crash in between leaves only `REQUESTED`)."""

    REQUESTED = "REQUESTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GmbPostAutomationMode(str, Enum):
    """GMB-12H-2: `GmbAutomationSettings.post_mode` — whether recurring-series
    Local Posts of a location may be approved by the system. Plain string
    column. `AUTO_SERIES` is only ever set through the post-automation consent
    endpoints (never the generic automation PUT), and it is only EFFECTIVE when
    `status == AUTOMATION_ENABLED`, an active current post consent exists, and
    the global `GMB_POST_AUTO_APPROVAL_ENABLED` flag is on."""

    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    AUTO_SERIES = "AUTO_SERIES"


class GmbPostSeriesApprovalMode(str, Enum):
    """GMB-12H-2: per-series opt-in. `AUTO` is accepted only while the location
    has an active post-automation consent."""

    MANUAL = "MANUAL"
    AUTO = "AUTO"


class GmbPostApprovedBy(str, Enum):
    """GMB-12H-2: who approved a Local Post's current `approved_*` snapshot."""

    OWNER = "OWNER"
    AUTOMATION_RULE = "AUTOMATION_RULE"


class GmbPostAutomationHoldReason(str, Enum):
    """GMB-12H-2: why a recurring-series draft was NOT approved by the system
    (it stays in the ordinary owner-approval path), or why an automated approval
    was withdrawn. Stable, classified codes — never provider text."""

    AUTOMATION_DISABLED = "AUTOMATION_DISABLED"  # global flag off or location kill switch
    AUTOMATION_NOT_ENABLED = "AUTOMATION_NOT_ENABLED"  # location post_mode is APPROVAL_REQUIRED
    CONSENT_UNAVAILABLE = "CONSENT_UNAVAILABLE"  # no active, current consent
    CONSENT_REVOKED = "CONSENT_REVOKED"  # withdrawn after revocation
    SERIES_MANUAL = "SERIES_MANUAL"  # withdrawn after the series was switched to MANUAL
    UNVALIDATED_SOURCE = "UNVALIDATED_SOURCE"  # not produced by the validated AI pipeline
    DRAFT_EDITED = "DRAFT_EDITED"
    CONTENT_INVALID = "CONTENT_INVALID"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    CTA_INVALID = "CTA_INVALID"
    IMAGE_UNAVAILABLE = "IMAGE_UNAVAILABLE"  # image mode on, image not SUCCEEDED
    IMAGE_NOT_PUBLISHABLE = "IMAGE_NOT_PUBLISHABLE"  # SUCCEEDED but fails media eligibility


class GmbPostCtaActionType(str, Enum):
    """GMB-8: Google LocalPost `callToAction.actionType` — the exact six
    currently-supported, non-deprecated values (deliberately excludes the
    deprecated `GET_OFFER`). This is GOOGLE's own enum, not a small,
    Sendlo-controlled set like `GmbPostType` — so unlike that enum, this
    value is stored on `GmbPostGenerationAttempt` as a PLAIN STRING
    column, never a native Postgres enum (same reasoning as
    `GmbReview.reply_state`/`GmbLocation.business_status`: a native enum
    would need an `ALTER TYPE ... ADD VALUE` migration the moment Google
    adds a seventh value). This Python enum exists purely so FastAPI/
    Pydantic can structurally reject an unknown action type with a 422
    before it ever reaches the service layer.

    OWNER-INPUT-ONLY (GMB-8): the AI generation contract never produces
    one of these — `GmbPostGenerationAttempt` has no generation-stage
    `cta_action_type` column at all (see that model's own docstring for
    why there is deliberately no such slot to fabricate into). Only the
    owner's own explicit `edit()` call ever sets `edited_cta_action_type`.

    Sendlo's own URL rule per action type (`gmb_post_publishing_service
    .validate_structured_cta`): `CALL` must NEVER carry a `url` (Google's
    own reference states the URL field must be left unset for the Call
    CTA — the location's own phone number is used instead); every other
    value REQUIRES one.
    """

    BOOK = "BOOK"
    ORDER = "ORDER"
    SHOP = "SHOP"
    LEARN_MORE = "LEARN_MORE"
    SIGN_UP = "SIGN_UP"
    CALL = "CALL"


class GmbPostScheduleStatus(str, Enum):
    """GMB-10F: lifecycle of ONE one-time schedule (`GmbPostSchedule`) — the
    owner's intention to publish an APPROVED post at a future instant. Stored
    as a plain string (same growth reasoning as `GmbPostWorkflowStatus`).
    Entirely separate from the post's own `workflow_status`: a scheduled post
    stays `APPROVED` until the worker actually publishes it.

      SCHEDULED  waiting for `scheduled_for`; editable/cancellable.
      PUBLISHING claimed by the worker (atomic DB claim); no owner mutation
                 (edit / cancel / reschedule / publish-now) can succeed.
      PUBLISHED  terminal — the existing 10E publish path created the post.
      FAILED     terminal — a definitive failure (publish rejected, or a
                 fire-time precondition such as IMAGE_UNAVAILABLE /
                 LOCATION_CONTENT_EXPIRED failed). Never auto-retried.
      UNKNOWN    terminal — the Google create outcome is ambiguous
                 (mirrors the post's `PUBLISH_UNKNOWN`); never auto-retried.
      CANCELLED  terminal — owner cancel, superseded by publish-now, or the
                 post was edited.
      MISSED     terminal — the due time passed by more than the grace window
                 without a claim (worker outage); never published late.
    """

    SCHEDULED = "SCHEDULED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"
    MISSED = "MISSED"


#: The two statuses that count as an "active" schedule — the partial unique
#: index `uq_gmb_post_schedules_active_per_post` is defined over exactly these.
ACTIVE_SCHEDULE_STATUSES = (GmbPostScheduleStatus.SCHEDULED.value, GmbPostScheduleStatus.PUBLISHING.value)


class GmbPostSeriesStatus(str, Enum):
    """GMB-10G: lifecycle of a recurring post SERIES (the recurrence definition).
    Plain string column. `ACTIVE <-> PAUSED`; `COMPLETED` and `CANCELLED` are
    terminal. There is deliberately no ERROR state: causes are `paused_reason`
    codes (OWNER, LOCATION_CONTENT_EXPIRED, LOCATION_DISABLED,
    ACCOUNT_DISCONNECTED, CONSECUTIVE_FAILURES, NO_APPROVALS)."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class GmbPostGenerationBlockReason(str, Enum):
    """GMB-11F: why generation was refused BEFORE any AI call — so no
    `GmbPostGenerationAttempt` row exists (that table records real provider
    attempts; its `error_kind`/`rejection_reason` describe AI/validation
    failures, never these). Stored on the series occurrence as
    `generation_block_reason`. Plain string column — same growth reasoning as
    every other status/reason string here."""

    # Automatic generation with no manual topic and no eligible Google service
    # (GMB-11C: the business category is never used as a topic instead).
    NO_TOPIC_AVAILABLE = "NO_TOPIC_AVAILABLE"
    # GMB-12G-1: the owner's exact manual topic was already judged unrelated to
    # this business (`rejection_reason = unrelated_topic`) within the block
    # window, or the model has just judged it so.
    TOPIC_UNRELATED = "TOPIC_UNRELATED"


class GmbPostSeriesOccurrenceStatus(str, Enum):
    """GMB-10G: lifecycle of ONE occurrence (one slot of one series). Plain
    string column. The scheduling/publishing states (`SCHEDULED`, `PUBLISHING`,
    `PUBLISHED`, `FAILED`, `UNKNOWN`, `MISSED`) are MIRRORED from the 10F
    `GmbPostSchedule`; the series worker never re-implements those transitions.

      PENDING_GENERATION -> GENERATING -> AWAITING_APPROVAL -> SCHEDULED
        -> PUBLISHING -> PUBLISHED | FAILED | UNKNOWN | MISSED
      side exits: GENERATION_FAILED, EXPIRED (never approved in time),
                  SKIPPED (owner), CANCELLED (series paused/cancelled/edited).
    """

    PENDING_GENERATION = "PENDING_GENERATION"
    GENERATING = "GENERATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SCHEDULED = "SCHEDULED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    GENERATION_FAILED = "GENERATION_FAILED"
    EXPIRED = "EXPIRED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    MISSED = "MISSED"


#: Non-terminal occurrence statuses ("open"). Only NEW-slot materialization is
#: capped by how many of these a series has, so the cap can never block an
#: already-open (approved / scheduled / publishing) occurrence.
OPEN_OCCURRENCE_STATUSES = (
    GmbPostSeriesOccurrenceStatus.PENDING_GENERATION.value,
    GmbPostSeriesOccurrenceStatus.GENERATING.value,
    GmbPostSeriesOccurrenceStatus.AWAITING_APPROVAL.value,
    GmbPostSeriesOccurrenceStatus.SCHEDULED.value,
    GmbPostSeriesOccurrenceStatus.PUBLISHING.value,
)


class GmbPerformanceSyncStatus(str, Enum):
    """Task 16: outcome of a location's latest performance sync. A plain string column, like `GmbAuditStatus`."""

    PENDING = "PENDING"  # never finished yet
    OK = "OK"
    RETRYING = "RETRYING"  # temporary failure (rate limit, Google error); tried again soon
    BLOCKED = "BLOCKED"  # Google refused or doesn't know the location; tried again the next day
    RECONNECT_REQUIRED = "RECONNECT_REQUIRED"  # access was revoked; continues once the owner reconnects


class GmbAuditStatus(str, Enum):
    """GMB-AUDIT-1 lifecycle of one Google Business Profile audit. Stored as a
    plain string (same reasoning as `GmbReview.reply_state`): later phases add
    states (e.g. report generation) without an `ALTER TYPE` migration.

    QUEUED -> COLLECTING -> ANALYZING -> AI_ANALYZING -> COMPLETED | PARTIAL
    FAILED is terminal: the run could not produce a usable result at all (no
    Google source succeeded, the account is unusable, or retries ran out).
    PARTIAL is a usable, complete result where one or more sources failed or
    were unavailable; the affected domains say so explicitly."""

    QUEUED = "QUEUED"
    COLLECTING = "COLLECTING"
    ANALYZING = "ANALYZING"
    AI_ANALYZING = "AI_ANALYZING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


#: A running audit holds the per-location slot (partial unique index).
ACTIVE_AUDIT_STATUSES = (
    GmbAuditStatus.QUEUED.value,
    GmbAuditStatus.COLLECTING.value,
    GmbAuditStatus.ANALYZING.value,
    GmbAuditStatus.AI_ANALYZING.value,
)


class GmbAuditActionStatus(str, Enum):
    """GMB-AUDIT-5: the OWNER's lifecycle of an Action Center item. Only the owner moves it (never an audit):
    OPEN <-> IN_PROGRESS, either -> COMPLETED | DISMISSED, and COMPLETED | DISMISSED -> OPEN (reopen).
    COMPLETED means "the owner says they did it" — never that the issue is fixed; that is
    `GmbAuditActionVerification.VERIFIED_FIXED`, set only by a later audit."""

    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    DISMISSED = "DISMISSED"


#: Allowed owner transitions (same-status requests are idempotent no-ops).
AUDIT_ACTION_TRANSITIONS: dict[str, frozenset[str]] = {
    "OPEN": frozenset({"IN_PROGRESS", "COMPLETED", "DISMISSED"}),
    "IN_PROGRESS": frozenset({"OPEN", "COMPLETED", "DISMISSED"}),
    "COMPLETED": frozenset({"OPEN"}),
    "DISMISSED": frozenset({"OPEN"}),
}

#: Why an owner dismissed an action (codes only — no free text is stored).
AUDIT_ACTION_DISMISS_REASONS = ("NOT_APPLICABLE", "ALREADY_HANDLED", "NOT_A_PRIORITY")


class GmbAuditActionVerification(str, Enum):
    """GMB-AUDIT-5: what LATER AUDITS say about the issue (independent of the owner's status).
    PENDING        no audit has re-checked it since the action was raised;
    STILL_DETECTED a later audit still found the issue (shown when the owner marked it COMPLETED);
    VERIFIED_FIXED a later audit evaluated the same check and it now passes / no longer applies.
                   Terminal for this action: if the issue comes back, a NEW action is raised."""

    PENDING = "PENDING"
    STILL_DETECTED = "STILL_DETECTED"
    VERIFIED_FIXED = "VERIFIED_FIXED"


class GmbAuditScheduleStatus(str, Enum):
    """GMB-AUDIT-5: a location's recurring audit schedule. ACTIVE <-> PAUSED; CANCELLED is terminal (a new
    schedule can then be created). Causes of an automatic pause are `paused_reason` codes, same convention
    as `GmbPostSeriesStatus`: OWNER, ACCOUNT_DISCONNECTED, LOCATION_CONTENT_EXPIRED, LOCATION_UNAVAILABLE (no longer on the
    owner's Google account), CONSECUTIVE_FAILURES."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"


AUDIT_SCHEDULE_PAUSE_REASONS = (
    "OWNER", "ACCOUNT_DISCONNECTED", "LOCATION_CONTENT_EXPIRED", "LOCATION_UNAVAILABLE", "CONSECUTIVE_FAILURES",
)
#: Supported cadences, in weeks: weekly, fortnightly, every 4 weeks. Every option re-audits inside the 30-day
#: result window; nothing more frequent than weekly is allowed (Google read quota + AI cost per run).
AUDIT_SCHEDULE_INTERVAL_WEEKS = (1, 2, 4)


class GmbLocationPhotoStatus(str, Enum):
    """GMB-PHOTOS-1: an owner-uploaded business photo.

    QUEUED     stored privately in Sendlo, waiting for the worker;
    UPLOADING  claimed by a worker run (`claim_token`);
    PUBLISHED  Google created the media item (`google_media_name` is kept for at most
               the 30-day Content window, then cleared — the photo stays PUBLISHED);
    FAILED     no Google media item exists; `failure_retryable` says whether the owner
               can retry (a definitive Google rejection or invalid file is permanent);
    UNKNOWN    the `media.create` outcome is ambiguous (timeout / 5xx / a worker died
               after sending it): Google MAY have created the photo. Never retried
               automatically — `media.create` has no idempotency key, so a blind retry
               could publish a duplicate. Only an explicit owner retry that accepts the
               duplicate risk moves it on;
    REMOVED    no longer on Google — deleted by the owner through Sendlo, or found
               missing by a sync (removed outside Sendlo)."""

    QUEUED = "QUEUED"
    UPLOADING = "UPLOADING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    REMOVED = "REMOVED"


#: `MediaItem.locationAssociation.category` values accepted for bulk upload. COVER and
#: PROFILE (LOGO is a deprecated alias of PROFILE) are single-slot images that REPLACE the
#: current one, so they are deliberately not offered by a bulk upload.
GMB_LOCATION_PHOTO_CATEGORIES = (
    "ADDITIONAL", "EXTERIOR", "INTERIOR", "PRODUCT", "AT_WORK", "FOOD_AND_DRINK",
    "MENU", "COMMON_AREA", "ROOMS", "TEAMS",
)
