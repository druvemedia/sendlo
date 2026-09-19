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


class GmbPostType(str, Enum):
    """Google Business Profile post categories generation supports
    (AI-COMMON-4). A deliberately small, closed set of the three
    long-standing GBP post categories — Sendlo's own operational
    taxonomy for the GENERATION contract, not verified this session
    against Google's current live API documentation (nothing here ever
    calls Google's Posts API — see `gmb_post_generation_service.py`'s
    module docstring). OFFER/EVENT require the caller to explicitly
    supply offer/event details; generation never invents them.
    """

    UPDATE = "UPDATE"
    OFFER = "OFFER"
    EVENT = "EVENT"


class GmbPostGenerationStatus(str, Enum):
    """Outcome of one AI post-generation attempt (AI-COMMON-4). Same
    reasoning as `GmbReplyGenerationStatus`."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
