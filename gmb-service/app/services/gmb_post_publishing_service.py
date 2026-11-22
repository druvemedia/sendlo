"""GMB-6: the business-owner edit/approve/publish workflow for Google
Business Profile Local Posts. Deliberately a SEPARATE service from
`GmbPostGenerationService` (AI-COMMON-4) — that module has its own static
guard (`test_gmb_post_no_google_publishing.py`) asserting it never imports
`google_client`, and this phase's own boundary guard
(`test_gmb_post_publishing_boundary.py`) keeps `create_local_post` isolated
to exactly this file. `GmbPostGenerationAttempt` rows are shared (this
service edits/approves/publishes the SAME row generation created), but the
two services never import each other.

Unlike `GmbReplyGenerationService` (workflow fields live on the "current"
attempt of many, selected via `is_current`), a post has no such pointer —
every `GmbPostGenerationAttempt` row is independently addressed by its own
id. `edit`/`approve`/`publish` all act on ONE SPECIFIC row, loaded by
`post_id`, under a single per-post Redis lock (`gmb-post-publish:{post_id}`)
— reused across all three operations so an edit can never mutate the
payload mid-publish, an approval can never race a publish, and two
publish requests for the same post can never both proceed.

--- Post type boundary (see `GmbPostType`'s own docstring for the full,
GMB-6 FIX-A corrected Google-contract verification) ---
Google's LocalPost `topicType EVENT` requires a fully-populated `event`
object (`LocalPostEvent.schedule` — start/end date AND time); `OFFER`
requires an `offer` object (`couponCode`/`redeemOnlineUrl`/
`termsConditions`). Sendlo's current architecture captures NONE of this as
structured data (`offer_details`/`event_details` are free-text prompt
hints) — fabricating any of it to satisfy Google's requirement is
explicitly forbidden. `publish()` therefore only ever succeeds for
`GmbPostType.UPDATE` (mapped to Google's `STANDARD` topicType); `OFFER`/
`EVENT` publish attempts are rejected with a controlled failure, never a
fabricated request.

--- Structured callToAction (GMB-8, OWNER-INPUT-ONLY) ---
`UPDATE` posts may additionally carry a structured `callToAction`
(`actionType` + `url`) — see `GmbPostCtaActionType`'s own docstring for
the exact contract and Sendlo's per-type URL rule. This is entirely
owner-input: the AI never produces one (no generation-stage column
exists to fabricate into — see `GmbPostGenerationAttempt`'s own
docstring), so `approve()` always sources it from `edited_cta_action_type`
/`edited_cta_url` directly, never from a nonexistent "AI-generated
original." `cta_text` remains independent free display text, never
parsed into and never a fallback for the structured pair.

--- Reconciliation (unlike a review's single reply slot) ---
A Local Post is a brand-new independent Google resource on every create —
there is no pre-existing "slot" to conflict with. The ONLY thing GMB-6
persists from Google is `google_post_resource_id` (the created post's own
resource name) for later reconciliation; matching a post by content
(searching Google's list and guessing) is explicitly forbidden.

GMB-6 FIX-A distinguishes two outcomes a failed `publish()` can land in
(see `GmbPostWorkflowStatus`'s own docstring for the full state-machine
description):
  - `PUBLISH_FAILED` — Google DEFINITIVELY rejected the request (a
    classified 403/404/429, a 401 that still failed after one refresh,
    or a confirmed-created-but-wrong-content/state result, which still
    has a persisted resource id to reconcile against). Safe to retry via
    the normal publish endpoint — retrying can never create a duplicate,
    either because Google definitively never created anything, or because
    a persisted resource id makes any retry reconcile-first.
  - `PUBLISH_UNKNOWN` — the create's outcome is AMBIGUOUS: no resource id
    was obtained, no definitive rejection was established, and Google may
    have applied the write anyway (timeout, network disconnect, an
    unclassified 5xx, or a malformed 200 body). THIS IS THE PRIMARY
    DUPLICATE-PREVENTION INVARIANT: `publish()` refuses to run again while
    the current attempt is `PUBLISH_UNKNOWN` — there is no safe automated
    reconciliation (no resource id to GET, and content-based/list-based
    matching is explicitly forbidden — see Step 9/10 of this phase's
    spec). The owner's own explicit `edit()` call is the only recovery
    path (it always was the sanctioned way out of a terminal state — see
    `edit`'s own docstring); choosing to edit and republish from
    `PUBLISH_UNKNOWN` is an accepted, informed risk of leaving an orphaned
    Google post behind, not a technical guarantee against it.

--- Media (GMB-10E) ---
A post whose generated thumbnail (GMB-10D) is eligible is published with
`media: [{"mediaFormat": "PHOTO", "sourceUrl": <public thumbnail URL>}]`
(`sourceUrl` is the only supported LocalPost MediaItem data field). Eligibility
is decided in ONE place, `app.services.image.media_eligibility`; a post without
an eligible image is published text-only exactly as before (an image problem
never fails an otherwise valid post). The image is NEVER regenerated here: it is
a stored, reusable asset, so a retry re-sends the same source URL. If Google
DEFINITIVELY rejects the request with a 400/422 whose structured error names
ONLY the `media` field (nothing was created), the same publish call retries once
WITHOUT media and, if that succeeds, records
`google_media_status = TEXT_ONLY_MEDIA_REJECTED`. Any other 400/422 (a text/CTA
problem, or no field information) keeps the image and fails normally.

--- Crash-window guard (GMB-10E) ---
Google's create call has no idempotency key. Everything above already covers an
ambiguous RESPONSE (an exception -> `PUBLISH_UNKNOWN`) and a persisted resource
id (reconcile by GET). What it did not cover is a PROCESS CRASH after Google
accepted the create but before any outcome was recorded: the row would still say
APPROVED/PUBLISH_FAILED with no resource id and a retry would create a second
post. `google_create_started_at` closes that: it is committed immediately before
each create call and cleared when an outcome is recorded; finding it still set
(with no resource id) at the start of a publish means the previous attempt's
outcome is unknown, so the post moves to `PUBLISH_UNKNOWN` and is not retried
automatically. Recovery is the same as for every other ambiguous outcome: the
owner verifies on Google and explicitly `edit()`s. There is deliberately no
content- or list-based matching against Google's posts.

--- Scheduling interaction (GMB-10F) ---
A one-time schedule (`GmbPostSchedule`, see `gmb_post_schedule_service`) is a
separate entity; this service stays the ONLY code path that creates a Google
post. Two owner operations interact with an ACTIVE schedule, both through the
schedule repository's conditional updates (never a blind write):
  * `edit()` of a post with a SCHEDULED schedule cancels it (`POST_EDITED`) in
    the same transaction and reverts the post to EDITED (content changed, so
    re-approval and a NEW schedule are required); if the schedule is already
    PUBLISHING the edit is refused with a 409;
  * `publish()` (publish-now) supersedes a SCHEDULED schedule (`SUPERSEDED`)
    and then publishes exactly as before; if the schedule is already
    PUBLISHING the request is refused with a 409. The scheduler worker calls
    `publish_scheduled()` after its own atomic claim, which skips
    that supersede step and nothing else.
A post with no schedule (or a service built without a schedule repository)
behaves exactly as it did before 10F.

--- Live post update / unpublish (GMB-12H-1) ---
Two explicit owner actions on a PUBLISHED post, both addressed ONLY by the
stored `google_post_resource_id` (never a create, never a search):
  * `google_update()` — the request carries the new content and IS the
    approval of it. Google is PATCHed first (`summary`, plus `callToAction`
    whenever a CTA is set or being removed; never `media`); only after
    Google confirms it are `edited_*`/`approved_*` and `google_updated_at`
    written. The post stays PUBLISHED with the same resource id. A failure
    (including an ambiguous timeout) changes nothing locally, and retrying is
    always safe: the same PATCH applied twice yields the same post.
  * `google_unpublish()` — DELETEs the exact resource; a Google 404 counts as
    already deleted. Only a confirmed delete moves the post to UNPUBLISHED
    (resource id cleared, `google_deleted_at` set); a repeated request on an
    UNPUBLISHED post is a no-op success. A failed delete leaves it PUBLISHED.
`edit()`/`approve()`/`publish()` are unchanged. Every request and outcome is
written to the append-only `gmb_post_google_actions` audit table. Neither
action is possible once the resource id has been cleared by retention.

--- Retention ---
`google_post_resource_id` is treated as Business Profile API Content, same
"no identifier exemption" policy already locked for review/location
identifiers (see `GmbPostGenerationAttempt`'s own docstring) — capped by
`google_post_content_expires_at` and cleared opportunistically on read.
Publishing never extends any OTHER Content's retention window.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    GmbPostApprovedBy,
    GmbPostGenerationStatus,
    GmbPostGoogleAction,
    GmbPostGoogleActionOutcome,
    GmbPostType,
    GmbPostWorkflowStatus,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_google_action_repository import GmbPostGoogleActionRepository
from app.repositories.gmb_post_schedule_repository import GmbPostScheduleRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.services.ai.post_validation import (
    validate_edited_optional_field,
    validate_edited_post_body,
    validate_structured_cta,
)
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GoogleOAuthError,
    GoogleOAuthGrantInvalidError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.image.image_storage import PostImageStore
from app.services.image.media_eligibility import (
    MEDIA_ATTACHED,
    MEDIA_UNCONFIRMED,
    TEXT_ONLY_MEDIA_REJECTED,
    TEXT_ONLY_NO_IMAGE,
    media_confirmed_by_google,
    resolve_thumbnail_media,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_publishing")

# A post may (re)start publishing from APPROVED (first attempt) or
# PUBLISH_FAILED (a DEFINITIVE prior failure — always safe to retry, see
# the module docstring). PUBLISHED itself short-circuits inside
# `publish()`. GENERATED/EDITED are deliberately NOT publishable.
#
# GMB-6 FIX-A: PUBLISH_UNKNOWN is DELIBERATELY EXCLUDED from this set —
# this is the primary duplicate-prevention invariant. An ambiguous prior
# create outcome must never be retried by the normal publish endpoint;
# only the owner's own explicit `edit()` call can move a post out of
# PUBLISH_UNKNOWN (see `GmbPostWorkflowStatus`'s own docstring).
_PUBLISHABLE_WORKFLOW_STATES = {
    GmbPostWorkflowStatus.APPROVED.value,
    GmbPostWorkflowStatus.PUBLISHED.value,
    GmbPostWorkflowStatus.PUBLISH_FAILED.value,
}

# GMB-I3-PHASE-1: a post may be approved ONLY from a fresh, unapproved draft
# — GENERATED (never touched) or EDITED (the owner's own change). This is
# the state-machine gate `approve()` was previously missing entirely (it
# used to call `_locked_post` with `allowed_statuses=None`, same as
# `edit()` — but unlike `edit()`, "approve from anywhere" was never the
# documented/intended contract, see `GmbPostWorkflowStatus`'s own
# docstring's linear GENERATED -> EDITED -> APPROVED -> PUBLISHED chain).
#
# Closing this gate is the fix for the confirmed duplicate-post
# vulnerability: without it, `PUBLISH_UNKNOWN -> approve() -> publish()`
# let a caller silently flip `workflow_status` to `APPROVED` without ever
# going through `edit()` (the only method that clears
# `google_post_resource_id`) — so the immediately following `publish()`
# call would see `google_post_resource_id is None` and issue a second,
# blind `create_local_post`, exactly the duplicate the `PUBLISH_UNKNOWN`
# state exists to prevent. `APPROVED`/`PUBLISHED`/`PUBLISH_FAILED` are
# excluded too, for full conformance with the documented table (their own
# re-approve bypass was lower severity — `publish()`'s reconciliation-
# before-write made it self-healing rather than duplicate-creating — but
# it was never a documented/intended transition either).
_APPROVABLE_WORKFLOW_STATES = {
    GmbPostWorkflowStatus.GENERATED.value,
    GmbPostWorkflowStatus.EDITED.value,
}

# The generic "already past the draft stage" approve rejection — deliberately
# NOT the publish-specific "must be approved before it can be published"
# message (reusing that one here would be actively misleading: the post in
# question HAS already been approved, possibly published, at least once).
_APPROVE_ALREADY_PAST_DRAFT_MESSAGE = "This post has already been approved. Edit it to approve a new version."

# POST-MGMT-2: discard / restore. Only a post that is not, and never was, live on
# Google can be discarded; a PUBLISH_UNKNOWN post must be reconciled first (its
# Google outcome may be a live post). PUBLISHED/UNPUBLISHED keep their history and
# use "Remove from Google" instead.
_DISCARDABLE_WORKFLOW_STATES = {
    GmbPostWorkflowStatus.GENERATED.value,
    GmbPostWorkflowStatus.EDITED.value,
    GmbPostWorkflowStatus.APPROVED.value,
    GmbPostWorkflowStatus.PUBLISH_FAILED.value,
}
_NOT_DISCARDABLE_MESSAGE = (
    "Only an unpublished post can be discarded. A published post keeps its history; "
    "remove it from Google instead."
)
_DISCARD_UNKNOWN_MESSAGE = (
    "This post's publication couldn't be confirmed. Check Google first; "
    "it can't be discarded until its status is known."
)
_DISCARDED_MESSAGE = "This post was discarded. Restore it first."

# POST-SAFE-1: a PUBLISH_FAILED post that still holds a Google resource id is one
# where Google DID create a post whose content didn't confirm (REJECTED, a
# different summary, or a CTA mismatch) — that post may be live. `edit()` and
# `restore()` both clear the resource id, so editing it (or discarding then
# restoring it) and publishing again would create a SECOND Google post. Until a
# deliberate path exists (remove the Google copy first, or update it in place),
# both are refused; retrying the approved text stays safe because `publish()`
# reconciles against the stored id and never creates blindly.
GOOGLE_POST_MAY_EXIST_REASON = "GOOGLE_POST_MAY_EXIST"
_GOOGLE_POST_MAY_EXIST_MESSAGE = (
    "Google may already show a version of this post, so it can't be changed or set aside "
    "here — that could create a duplicate. Retry publishing the same text, or check your "
    "Google Business Profile first."
)


def google_post_may_exist(post: GmbPostGenerationAttempt) -> bool:
    """POST-SAFE-1: True when a failed publish left a Google post that may be live."""
    return post.workflow_status == GmbPostWorkflowStatus.PUBLISH_FAILED.value and bool(post.google_post_resource_id)


def _refuse_if_google_post_may_exist(post: GmbPostGenerationAttempt) -> None:
    if google_post_may_exist(post):
        raise _action_error(ConflictException, _GOOGLE_POST_MAY_EXIST_MESSAGE, GOOGLE_POST_MAY_EXIST_REASON)
_NOT_DISCARDED_MESSAGE = "Only a discarded post can be restored."
_DISCARD_WHILE_PUBLISHING_MESSAGE = (
    "This post is being published by its schedule right now and cannot be discarded; "
    "check its status again in a moment"
)

# GMB-6 FIX-A / GMB-I3-PHASE-1: the ONE wording `_locked_post` raises
# whenever `workflow_status == PUBLISH_UNKNOWN`, regardless of which
# operation (`publish()` originally, now `approve()` too) triggered it —
# a single source of truth so the owner sees identical recovery guidance
# no matter which button (or which stale client) they hit.
_PUBLISH_UNKNOWN_MESSAGE = (
    "This post's previous publish outcome could not be confirmed and requires "
    "manual verification (check Google Business Profile directly) before it can "
    "be edited and republished — it cannot be retried automatically"
)

_SCHEDULE_PUBLISHING_EDIT_MESSAGE = (
    "This post is being published by its schedule right now and cannot be edited; "
    "check its status again in a moment"
)
_SCHEDULE_PUBLISHING_NOW_MESSAGE = (
    "This post is already being published by its schedule; check its status again in a moment"
)

_TITLE_MAX_CHARS = 255
_CTA_MAX_CHARS = 255


# GMB-12H-1: stable `errors[].reason` values for the live-post actions, so a
# client never parses a message.
class GoogleActionReason:
    NOT_PUBLISHED = "NOT_PUBLISHED"
    GOOGLE_LINK_UNAVAILABLE = "GOOGLE_LINK_UNAVAILABLE"
    UNSUPPORTED_POST_TYPE = "UNSUPPORTED_POST_TYPE"
    INVALID_CONTENT = "INVALID_CONTENT"
    LOCATION_UNAVAILABLE = "LOCATION_UNAVAILABLE"
    ACCOUNT_DISCONNECTED = "ACCOUNT_DISCONNECTED"
    GOOGLE_POST_NOT_FOUND = "GOOGLE_POST_NOT_FOUND"
    GOOGLE_AUTH_FAILED = "GOOGLE_AUTH_FAILED"
    GOOGLE_PERMISSION_DENIED = "GOOGLE_PERMISSION_DENIED"
    GOOGLE_RATE_LIMITED = "GOOGLE_RATE_LIMITED"
    GOOGLE_REJECTED = "GOOGLE_REJECTED"
    GOOGLE_RESPONSE_MISMATCH = "GOOGLE_RESPONSE_MISMATCH"
    GOOGLE_UNAVAILABLE = "GOOGLE_UNAVAILABLE"
    # success notes (audit only)
    GOOGLE_ALREADY_DELETED = "GOOGLE_ALREADY_DELETED"
    ALREADY_UNPUBLISHED = "ALREADY_UNPUBLISHED"


def _action_error(exc_cls, message: str, reason: str):
    return exc_cls(message, errors=[{"code": exc_cls.error_code, "message": message, "reason": reason}])


# Google failures of a live-post action -> (reason, owner-facing message).
_GOOGLE_FAILURES = (
    (GoogleResourceNotFoundError, GoogleActionReason.GOOGLE_POST_NOT_FOUND,
     "This post no longer exists on Google Business Profile"),
    (GoogleAuthExpiredError, GoogleActionReason.GOOGLE_AUTH_FAILED,
     "Google rejected the account's authorization; reconnect the Google account and try again"),
    # Dead refresh grant (`invalid_grant`): must precede the generic
    # ExternalServiceException row it subclasses, which would otherwise say
    # GOOGLE_UNAVAILABLE / "safe to try again".
    (GoogleOAuthGrantInvalidError, GoogleActionReason.GOOGLE_AUTH_FAILED,
     "Google rejected the account's authorization; reconnect the Google account and try again"),
    (GooglePermissionDeniedError, GoogleActionReason.GOOGLE_PERMISSION_DENIED,
     "Google denied permission to change this post"),
    (GoogleRateLimitedError, GoogleActionReason.GOOGLE_RATE_LIMITED,
     "Google is rate limiting requests; try again in a few minutes"),
    (GoogleInvalidRequestError, GoogleActionReason.GOOGLE_REJECTED,
     "Google rejected the change"),
    (ExternalServiceException, GoogleActionReason.GOOGLE_UNAVAILABLE,
     "Google could not be reached or did not confirm the change; it is safe to try again"),
)


def _build_cta_payload(action_type: str | None, url: str | None) -> dict | None:
    """GMB-8: builds the exact `callToAction` object to send Google, or
    `None` when no structured CTA was approved (the caller omits the key
    entirely in that case — never an empty/null `callToAction`). `url` is
    deliberately never included for `CALL` (Google's own documented rule
    — see `GmbPostCtaActionType`'s docstring), never sent as `"url": None`
    for any type."""
    if action_type is None:
        return None
    cta: dict = {"actionType": action_type}
    if url is not None:
        cta["url"] = url
    return cta


def _cta_matches_approved(action_type: str | None, url: str | None, returned: object) -> bool:
    """GMB-8: verifies Google's own returned `callToAction` (if any)
    actually matches what was approved — mirrors the existing `summary`/
    `state` confirmation `publish()` already requires (an HTTP 200 alone
    is never sufficient). A no-op (`True`) when no structured CTA was
    approved — nothing to verify. Any mismatch here is always classified
    as a DEFINITIVE failure by the caller (never `PUBLISH_UNKNOWN`) since
    a resource id is already known by the time this runs."""
    if action_type is None:
        return True
    if not isinstance(returned, dict):
        return False
    if returned.get("actionType") != action_type:
        return False
    returned_url = returned.get("url")
    if action_type == "CALL":
        return not returned_url
    return returned_url == url


class GmbPostPublishingService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        redis_client: RedisClient,
        location_repo: GmbLocationRepository,
        context_repo: BusinessContextRepository,
        account_repo: GmbAccountRepository,
        attempt_repo: GmbPostGenerationAttemptRepository,
        oauth_service: GmbOAuthService,
        google_client: GoogleBusinessProfileClient,
        image_store: PostImageStore | None = None,
        schedule_repo: GmbPostScheduleRepository | None = None,
        action_repo: GmbPostGoogleActionRepository | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._redis = redis_client
        self._locations = location_repo
        self._contexts = context_repo
        self._accounts = account_repo
        self._attempts = attempt_repo
        self._oauth = oauth_service
        self._google = google_client
        # GMB-10E: optional — `None` (every pre-10E caller) means text-only.
        self._image_store = image_store
        # GMB-10F: optional — `None` (every pre-10F caller) means "no schedule
        # interaction", i.e. exactly the previous behaviour.
        self._schedules = schedule_repo
        # GMB-12H-1: the live-post action audit trail (same session).
        self._actions = action_repo or GmbPostGoogleActionRepository(db)

    # ------------------------------------------------------------------
    async def _locked_post(
        self,
        *,
        user_id: uuid.UUID,
        post_id: uuid.UUID,
        allowed_statuses: set[str] | None,
        # GMB-I3-PHASE-1: `invalid_status_message` defaults to `publish()`'s
        # own original wording, so `publish()`'s own call site (unchanged)
        # is byte-for-byte unaffected. `approve()` passes its own distinct
        # message instead (`_APPROVE_ALREADY_PAST_DRAFT_MESSAGE`) — reusing
        # publish's "must be approved before it can be published" for a
        # REJECTED APPROVE call would be actively misleading (the post may
        # already have been approved, or even published, at least once).
        # `publish_unknown_message` defaults to `_PUBLISH_UNKNOWN_MESSAGE`
        # and both callers currently use that same default — a single
        # source of truth, never overridden today.
        invalid_status_message: str = "This post must be approved before it can be published",
        publish_unknown_message: str = _PUBLISH_UNKNOWN_MESSAGE,
    ) -> tuple[GmbPostGenerationAttempt, str, bool]:
        """Acquire-lock-then-fetch prelude shared by `edit`/`approve`/
        `publish`. `allowed_statuses=None` means "any status" (edit is
        always allowed); otherwise the current `workflow_status` must be
        one of them or a `ConflictException` is raised."""
        lock_key = f"gmb-post-publish:{post_id}"
        lock_ttl = int(self._settings.gmb_post_ai_chain_timeout_seconds) + int(
            self._settings.gmb_post_publish_lock_ttl_margin_seconds
        )
        acquired, backend_ok = await self._acquire_lock(lock_key, lock_ttl)
        if backend_ok and not acquired:
            raise ConflictException("A post operation is already in progress for this post")
        try:
            post = await self._attempts.get_owned_by_user(post_id=post_id, user_id=user_id, now=utcnow())
        except Exception:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise
        not_found = post is None or post.status != GmbPostGenerationStatus.SUCCEEDED
        if not_found:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise NotFoundException("Generated post not found")
        # POST-MGMT-2: a discarded post is set aside — every action except `restore`
        # (the only caller that lists DISCARDED) is refused, including `edit`.
        discarded = GmbPostWorkflowStatus.DISCARDED.value
        if post.workflow_status == discarded and (allowed_statuses is None or discarded not in allowed_statuses):
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            raise ConflictException(_DISCARDED_MESSAGE)
        if allowed_statuses is not None and post.workflow_status not in allowed_statuses:
            if backend_ok and acquired:
                await self._release_lock(lock_key)
            if post.workflow_status == GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value:
                # GMB-6 FIX-A: a distinct, more informative message — this
                # is not "not yet approved," it's "the previous attempt's
                # outcome is unknown and must not be retried automatically."
                raise ConflictException(publish_unknown_message)
            raise ConflictException(invalid_status_message)
        return post, lock_key, (backend_ok and acquired)

    async def _acquire_lock(self, key: str, ttl: int) -> tuple[bool, bool]:
        try:
            got = await self._redis.acquire_idempotency_lock(key, ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001
            logger.warning("gmb_post_publishing.lock_backend_unavailable", extra={"key": key})
            return True, False

    async def _release_lock(self, lock_key: str) -> None:
        try:
            await self._redis.release_idempotency_lock(lock_key)
        except Exception:  # noqa: BLE001 - lock release is best-effort
            pass

    # ------------------------------------------------------------------
    # Owner editing / approval — never calls Google.
    # ------------------------------------------------------------------
    async def edit(
        self,
        *,
        user_id: uuid.UUID,
        post_id: uuid.UUID,
        title: str | None,
        body: str,
        cta_text: str | None,
        cta_action_type: str | None = None,
        cta_url: str | None = None,
    ) -> GmbPostGenerationAttempt:
        """The owner directly changes the draft. Reverts a PUBLISHED/
        PUBLISH_FAILED/PUBLISH_UNKNOWN post back to EDITED and clears any
        previously persisted `google_post_resource_id` — an edit signals
        the owner wants a NEW version; a future `publish()` must create a
        fresh Google post rather than reconciling against the now-
        superseded one (GMB-6 does not implement Google-side post
        editing). This is deliberately the ONLY way out of
        `PUBLISH_UNKNOWN` (GMB-6 FIX-A) — an explicit owner action, never
        an automatic retry; see `GmbPostWorkflowStatus`'s own docstring
        for the accepted, informed risk this carries.

        GMB-8: `cta_action_type`/`cta_url` are the OWNER-INPUT-ONLY
        structured CTA fields — full-replace, same as every other field
        here: omitting them (passing `None`) means "no structured CTA,"
        including clearing a previously-set one. Never inferred from
        `cta_text`, which stays independent free display text."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=None
        )
        try:
            _refuse_if_google_post_may_exist(post)
            ok, reason = validate_edited_post_body(body, max_chars=self._settings.gmb_post_ai_output_max_chars)
            if not ok:
                raise ValidationException(f"Invalid post body ({reason})")
            ok, reason = validate_edited_optional_field(title, max_chars=_TITLE_MAX_CHARS)
            if not ok:
                raise ValidationException(f"Invalid post title ({reason})")
            ok, reason = validate_edited_optional_field(cta_text, max_chars=_CTA_MAX_CHARS)
            if not ok:
                raise ValidationException(f"Invalid CTA text ({reason})")
            ok, reason = validate_structured_cta(cta_action_type, cta_url)
            if not ok:
                raise ValidationException(f"Invalid structured CTA ({reason})")

            if self._schedules is not None:
                # GMB-10F: serialise with schedule create/claim on the post row,
                # then cancel an ACTIVE schedule (the approved content is about
                # to change, so the old approval and its time no longer apply).
                # Refused while the scheduler is publishing.
                await self._attempts.lock_for_update(post.id)
                _refuse_if_google_post_may_exist(post)  # the row was just refreshed
                outcome = await self._schedules.cancel_scheduled_for_post(
                    post.id,
                    reason="POST_EDITED",
                    message="The post was edited, so its schedule was cancelled; approve it again and schedule a new time",
                )
                if outcome == "publishing":
                    raise ConflictException(_SCHEDULE_PUBLISHING_EDIT_MESSAGE)

            post.edited_title = title
            post.edited_body = body
            post.edited_cta_text = cta_text
            post.edited_cta_action_type = cta_action_type
            post.edited_cta_url = cta_url
            post.edited_at = utcnow()
            post.workflow_status = GmbPostWorkflowStatus.EDITED.value
            post.google_post_resource_id = None
            post.google_post_content_expires_at = None
            # GMB-10E: the owner's explicit edit is the sanctioned recovery
            # from an unknown outcome, so it also clears the crash-window
            # marker and the previous publication's media result.
            post.google_create_started_at = None
            post.google_media_status = None
            # GMB-12H-1: those timestamps described the Google post whose link is
            # cleared above; a new version starts with none (history stays in the
            # `gmb_post_google_actions` audit trail).
            post.google_updated_at = None
            post.google_deleted_at = None
            await self._attempts.save(post)
            await self._db.commit()
            logger.info("gmb_post_publishing.edited", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def discard(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """POST-MGMT-2: the owner sets an unpublished post aside. The row is kept
        (never deleted); an ACTIVE one-time schedule is cancelled first, exactly as
        `edit` does, and refused while the scheduler is publishing it. Never calls
        Google. Approved content and every timestamp are left as they are.

        A post that has EVER been published (`published_at` set — e.g. a published
        post the owner then edited, whose earlier version is still live on Google)
        is refused too: discarding must never hide a publication from history."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id,
            post_id=post_id,
            allowed_statuses=_DISCARDABLE_WORKFLOW_STATES,
            invalid_status_message=_NOT_DISCARDABLE_MESSAGE,
            publish_unknown_message=_DISCARD_UNKNOWN_MESSAGE,
        )
        try:
            if post.published_at is not None:
                raise ConflictException(_NOT_DISCARDABLE_MESSAGE)
            # POST-SAFE-1: restore() clears the Google link, so discard → restore →
            # publish would bypass the edit guard and create a duplicate.
            _refuse_if_google_post_may_exist(post)
            if self._schedules is not None:
                await self._attempts.lock_for_update(post.id)
                # The row is now locked and refreshed: a scheduled publish may have
                # completed between the status check above and this lock.
                if post.workflow_status not in _DISCARDABLE_WORKFLOW_STATES or post.published_at is not None:
                    raise ConflictException(_NOT_DISCARDABLE_MESSAGE)
                _refuse_if_google_post_may_exist(post)
                outcome = await self._schedules.cancel_scheduled_for_post(
                    post.id,
                    reason="OWNER_CANCELLED",
                    message="The post was discarded, so its schedule was cancelled",
                )
                if outcome == "publishing":
                    raise ConflictException(_DISCARD_WHILE_PUBLISHING_MESSAGE)
            post.workflow_status = GmbPostWorkflowStatus.DISCARDED.value
            await self._attempts.save(post)
            await self._db.commit()
            logger.info("gmb_post_publishing.discarded", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def restore(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """POST-MGMT-2: a discarded post goes back to review — EDITED if the owner
        had edited it, else GENERATED — so it must be approved again and is never
        published or scheduled by this. Like `edit`, any stale Google link from an
        earlier failed attempt is cleared, so a later publish creates a fresh post."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id,
            post_id=post_id,
            allowed_statuses={GmbPostWorkflowStatus.DISCARDED.value},
            invalid_status_message=_NOT_DISCARDED_MESSAGE,
        )
        try:
            post.workflow_status = (
                GmbPostWorkflowStatus.EDITED.value if post.edited_body is not None else GmbPostWorkflowStatus.GENERATED.value
            )
            post.google_post_resource_id = None
            post.google_post_content_expires_at = None
            post.google_create_started_at = None
            post.google_media_status = None
            post.google_updated_at = None
            post.google_deleted_at = None
            await self._attempts.save(post)
            await self._db.commit()
            logger.info("gmb_post_publishing.restored", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def approve(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """Freezes the COMPLETE approved content (title/body/cta_text —
        every field publishing could use, see `GmbPostGenerationAttempt`'s
        own docstring) — the owner's own edit if one exists, else the AI's
        original output. Never calls Google.

        GMB-8: the structured CTA pair (`approved_cta_action_type`/
        `approved_cta_url`) is always sourced directly from
        `edited_cta_action_type`/`edited_cta_url` — there is NO
        generation-stage fallback (the AI never produces one; see
        `GmbPostGenerationAttempt`'s own docstring). Re-validated here as
        defense-in-depth even though `edit()` already validated it.

        GMB-I3-PHASE-1: only callable from `GENERATED`/`EDITED` (see
        `_APPROVABLE_WORKFLOW_STATES`) — this is the state-machine gate
        that closes the confirmed `PUBLISH_UNKNOWN -> approve -> publish ->
        blind Google create` vulnerability. `edit()` above is deliberately
        left unrestricted (unchanged) — reaching this method at all from a
        terminal state now requires the owner's own explicit `edit()` call
        first, exactly as documented."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id,
            post_id=post_id,
            allowed_statuses=_APPROVABLE_WORKFLOW_STATES,
            invalid_status_message=_APPROVE_ALREADY_PAST_DRAFT_MESSAGE,
        )
        try:
            effective_title = post.edited_title if post.edited_body is not None else post.title
            effective_body = post.edited_body if post.edited_body is not None else post.body
            effective_cta = post.edited_cta_text if post.edited_body is not None else post.cta_text
            effective_cta_action_type = post.edited_cta_action_type
            effective_cta_url = post.edited_cta_url

            ok, reason = validate_edited_post_body(
                effective_body or "", max_chars=self._settings.gmb_post_ai_output_max_chars
            )
            if not ok:  # pragma: no cover - defense in depth; generation/edit already enforce this
                raise ValidationException(f"Cannot approve an invalid post ({reason})")
            ok, reason = validate_structured_cta(effective_cta_action_type, effective_cta_url)
            if not ok:  # pragma: no cover - defense in depth; edit() already enforces this
                raise ValidationException(f"Cannot approve an invalid structured CTA ({reason})")

            post.approved_title = effective_title
            post.approved_body = effective_body
            post.approved_cta_text = effective_cta
            post.approved_cta_action_type = effective_cta_action_type
            post.approved_cta_url = effective_cta_url
            post.approved_at = utcnow()
            post.workflow_status = GmbPostWorkflowStatus.APPROVED.value
            # GMB-12H-2: provenance — an owner approval is never subject to the
            # automation consent checks (see `post_automation_service`).
            post.approved_by = GmbPostApprovedBy.OWNER.value
            post.automation_consent_id = None
            post.automation_check_version = None
            await self._attempts.save(post)
            await self._db.commit()
            logger.info("gmb_post_publishing.approved", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    # ------------------------------------------------------------------
    # Publishing — the ONLY code path in this codebase that calls
    # `GoogleBusinessProfileClient.create_local_post`.
    # ------------------------------------------------------------------
    async def publish(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """Publish-now (unchanged signature: no free-text parameter)."""
        return await self._publish_impl(user_id=user_id, post_id=post_id, from_schedule=False)

    async def publish_scheduled(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """GMB-10F: used ONLY by the schedule worker, after its own atomic claim
        of the schedule row. Identical to `publish` except it skips the
        publish-now supersede step."""
        return await self._publish_impl(user_id=user_id, post_id=post_id, from_schedule=True)

    async def _publish_impl(
        self, *, user_id: uuid.UUID, post_id: uuid.UUID, from_schedule: bool
    ) -> GmbPostGenerationAttempt:
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=_PUBLISHABLE_WORKFLOW_STATES
        )
        try:
            if post.workflow_status == GmbPostWorkflowStatus.PUBLISHED.value:
                # Idempotent short-circuit — no further Google call.
                return post

            if self._schedules is not None and not from_schedule:
                # GMB-10F publish-now: atomically supersede a SCHEDULED schedule
                # (whichever of this and the worker's claim commits first wins;
                # the loser gets zero rows / a 409). Refuse if the worker already
                # claimed it — the post is being published by the schedule.
                await self._attempts.lock_for_update(post.id)
                if post.workflow_status not in _PUBLISHABLE_WORKFLOW_STATES:  # changed since the first read
                    raise ConflictException("This post must be approved before it can be published")
                outcome = await self._schedules.cancel_scheduled_for_post(
                    post.id,
                    reason="SUPERSEDED",
                    message="The post was published immediately, replacing its schedule",
                )
                if outcome == "publishing":
                    raise ConflictException(_SCHEDULE_PUBLISHING_NOW_MESSAGE)

            if post.post_type != GmbPostType.UPDATE:
                # GMB-6 FIX-A: accurate per-type reasoning — EVENT needs a
                # structured event.schedule, OFFER needs a structured
                # offer object (couponCode/redeemOnlineUrl/
                # termsConditions); neither is captured by this product
                # today (see `GmbPostType`'s own docstring).
                required = "event scheduling" if post.post_type == GmbPostType.EVENT else "offer"
                return await self._fail_publish(
                    post,
                    error=(
                        f"Publishing {post.post_type.value} posts is not currently supported — Google "
                        f"requires structured {required} data this product does not capture"
                    ),
                )

            location = await self._locations.get_by_id(post.gmb_location_id, now=utcnow())
            if location is None or location.google_location_resource is None:
                return await self._fail_publish(
                    post,
                    error="Google Business Profile Content for this location has expired; "
                    "rediscover the location before publishing",
                )

            account = await self._accounts.get_by_id(location.gmb_account_id)
            if account is None or not account.connected:
                return await self._fail_publish(
                    post, error="Google account is not connected; reconnect before publishing"
                )

            if post.google_create_started_at is not None and not post.google_post_resource_id:
                # GMB-10E crash-window guard (see the module docstring): a
                # previous attempt committed "about to create" but never
                # recorded an outcome. Google may or may not have created the
                # post — never create a second one blindly.
                return await self._mark_unknown(
                    post,
                    error="A previous publish attempt started but its outcome was never recorded; "
                    "a post may have been created — verify directly on Google Business Profile "
                    "before editing and republishing",
                )

            # GMB-6 Step 8 immutability (GMB-8: extended to the structured
            # CTA pair) — the ONLY content this call will ever send to
            # Google, captured once, before any Google call.
            approved_body = post.approved_body
            approved_cta_action_type = post.approved_cta_action_type
            approved_cta_url = post.approved_cta_url

            post.publish_attempted_at = utcnow()
            await self._attempts.save(post)
            await self._db.commit()

            if post.google_post_resource_id:
                outcome = await self._reconcile_existing_post(post, account, approved_body)
                if outcome is not None:
                    return outcome
                # Existing resource is gone (404) — fall through to a
                # fresh create below.

            context = await self._contexts.get_by_location_id(location.id)
            language_code = context.language if context and context.language else "en"
            payload = {"languageCode": language_code, "summary": approved_body, "topicType": "STANDARD"}
            cta_payload = _build_cta_payload(approved_cta_action_type, approved_cta_url)
            if cta_payload is not None:
                payload["callToAction"] = cta_payload

            # GMB-10E: attach the post's own generated thumbnail when (and only
            # when) it is eligible; otherwise publish text-only, exactly as
            # before, recording why. See `media_eligibility`.
            media_decision = await resolve_thumbnail_media(
                post, store=self._image_store, settings=self._settings
            )
            if media_decision.media:
                payload["media"] = media_decision.media
            elif media_decision.text_only_status != TEXT_ONLY_NO_IMAGE:
                logger.info(
                    "gmb_post_publishing.publishing_text_only",
                    extra={"post_id": str(post.id), "reason": media_decision.text_only_status},
                )

            # GMB-10E crash-window marker: committed BEFORE Google is called,
            # cleared when an outcome is recorded (see the module docstring).
            post.google_create_started_at = utcnow()
            await self._attempts.save(post)
            await self._db.commit()

            try:
                result, media_dropped = await self._create_with_media_fallback(
                    account, location.google_location_resource, payload
                )
            except (
                GoogleAuthExpiredError,
                GooglePermissionDeniedError,
                GoogleResourceNotFoundError,
                GoogleRateLimitedError,
                GoogleInvalidRequestError,
                GoogleOAuthError,
            ) as exc:
                # DEFINITIVE: Google explicitly rejected the request (or a
                # 401 still failed after exactly one refresh+retry) —
                # never ambiguous, always safe to retry. (GMB-10E: a 400/422
                # is included — for a payload WITH media it was already
                # retried once text-only inside `_create_with_media_fallback`.)
                # `GoogleOAuthError`: ANY token-endpoint failure (dead grant,
                # 5xx, timeout, misconfiguration) happens BEFORE a create is
                # sent, or after a create Google definitively rejected (401 /
                # 400) — so no post can exist. It was previously caught by the
                # generic branch below and wrongly recorded as PUBLISH_UNKNOWN.
                return await self._fail_publish(post, error=str(exc)[:1000], cause=exc)
            except ExternalServiceException:
                # GMB-6 FIX-A: genuinely AMBIGUOUS create outcome (network
                # failure, timeout, unclassified 5xx) — no resource id to
                # reconcile against, and matching by content/list is
                # explicitly forbidden. This is NOT a definitive failure:
                # Google may have applied the write anyway. Recorded as
                # PUBLISH_UNKNOWN, which the normal publish endpoint
                # refuses to retry (see `_PUBLISHABLE_WORKFLOW_STATES`) —
                # only the owner's own explicit `edit()` can recover.
                return await self._mark_unknown(
                    post,
                    error="Publish outcome could not be confirmed after a network failure; "
                    "a post may have been created — verify directly on Google Business Profile "
                    "before editing and republishing",
                )

            name = result.get("name")
            state = result.get("state")
            summary = result.get("summary")

            if name and not name.startswith(f"{location.google_location_resource}/localPosts/"):
                # GMB-10E: Google returned a resource that is not a Local Post
                # of THIS location — never persist/trust a foreign reference.
                # Ambiguous (something may have been created elsewhere), so it
                # is treated like a malformed success, not a definitive failure.
                return await self._mark_unknown(
                    post, error="Google's response referenced an unexpected resource for this location"
                )

            if not name:
                # GMB-6 FIX-A: a 200-shaped response with no resource id
                # at all is exactly the "malformed success response where
                # Google may have accepted the create" case — ambiguous,
                # not definitive, since we cannot rule out a real post
                # having been created without any way to reference it.
                return await self._mark_unknown(
                    post, error=f"Google's response did not confirm a post was created (state={state!r})"
                )

            # From here on a `name` exists — Google definitively created
            # SOMETHING we can reference and reconcile against later, so
            # any remaining mismatch is a DEFINITIVE (not ambiguous)
            # failure: the resource id is persisted first so a retry
            # always reconciles via GET rather than blindly creating again.
            post.google_post_resource_id = name
            post.google_post_content_expires_at = utcnow() + timedelta(
                days=self._settings.gmb_post_content_retention_days
            )
            await self._attempts.save(post)
            await self._db.commit()

            if state == "REJECTED" or summary != approved_body:
                return await self._fail_publish(
                    post, error=f"Google did not confirm the post as submitted (state={state!r})"
                )

            # GMB-8: once a resource id exists (as it does here), a
            # structured-CTA mismatch is a DEFINITIVE failure, never
            # PUBLISH_UNKNOWN — the resource id already makes any retry
            # safe (it reconciles via `_reconcile_existing_post`, never a
            # blind create). This never happens when no CTA was approved
            # (`_cta_matches_approved` is a no-op in that case).
            if not _cta_matches_approved(approved_cta_action_type, approved_cta_url, result.get("callToAction")):
                return await self._fail_publish(
                    post,
                    error="Google did not confirm the requested call-to-action as submitted",
                )

            # GMB-10E: what happened to the thumbnail. Google's own media
            # metadata is checked for a PHOTO item; its URL is NOT compared with
            # ours (Google hosts/normalises its own copy).
            if media_dropped:
                media_status = TEXT_ONLY_MEDIA_REJECTED
            elif "media" in payload:
                media_status = MEDIA_ATTACHED if media_confirmed_by_google(result.get("media")) else MEDIA_UNCONFIRMED
            else:
                media_status = media_decision.text_only_status
            return await self._mark_published(post, media_status=media_status)
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def _reconcile_existing_post(
        self, post: GmbPostGenerationAttempt, account, approved_body: str
    ) -> GmbPostGenerationAttempt | None:
        """A `PUBLISH_FAILED` retry with a previously-persisted resource
        id (GMB-6 Step 10 idempotency: "if a Google LocalPost resource ID
        is already persisted, fetch/get that exact post" before deciding
        whether a fresh create is needed). Returns a terminal outcome, or
        `None` if the caller should proceed to create a fresh post (the
        old resource is gone).

        GMB-6 FIX-A note: a failure HERE (including an ambiguous 5xx/
        timeout on the GET itself) is always recorded as `PUBLISH_FAILED`,
        never `PUBLISH_UNKNOWN` — that state is specifically for "no
        resource id exists to check," which is never true in this method
        (it only runs when `post.google_post_resource_id` is already
        set). Retrying is always safe here: a retry re-enters this exact
        reconciliation method again (never a blind `create_local_post`).
        """
        try:
            existing = await self._fetch_local_post_with_retry(account, post.google_post_resource_id)
        except GoogleResourceNotFoundError:
            post.google_post_resource_id = None
            post.google_post_content_expires_at = None
            await self._attempts.save(post)
            await self._db.commit()
            return None
        except (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleRateLimitedError, GoogleOAuthGrantInvalidError) as exc:
            return await self._fail_publish(post, error=str(exc)[:1000], cause=exc)
        except ExternalServiceException as exc:
            return await self._fail_publish(
                post, error=f"Could not verify a previous publish attempt: {exc}"[:1000]
            )

        if existing.get("summary") == approved_body and existing.get("state") != "REJECTED":
            if media_confirmed_by_google(existing.get("media")):
                media_status = MEDIA_ATTACHED
            elif post.image_status == "SUCCEEDED":
                media_status = MEDIA_UNCONFIRMED
            else:
                media_status = TEXT_ONLY_NO_IMAGE
            return await self._mark_published(post, media_status=media_status)
        # Materially different (or rejected) — never silently create a
        # duplicate; the owner must edit + re-approve to try again.
        return await self._fail_publish(
            post,
            error="A previously created Google post no longer matches the approved content; "
            "edit and re-approve to publish a new version",
        )

    async def _create_with_media_fallback(
        self, account, location_resource: str, payload: dict
    ) -> tuple[dict, bool]:
        """Create the post; returns `(result, media_dropped)`.

        GMB-10E-FIX-1: a 400/422 for a payload WITH media triggers the single
        text-only retry ONLY when Google's own structured error shows the
        rejection was caused by the `media` field
        (`GoogleInvalidRequestError.is_media_rejection`). Google created nothing
        in that case, so retrying without the image is safe, and it is done at
        most once. Any other 400/422 — a summary/CTA/topicType/languageCode
        problem, or one with no field information at all — is a normal definitive
        failure that keeps the image: removing it would not fix the post, and
        the same stored thumbnail is reused on the owner's retry. Every other
        error (timeout/5xx -> ambiguous, 401/403/404/429) propagates untouched;
        media is never dropped for those."""
        try:
            return await self._create_local_post_with_retry(account, location_resource, payload), False
        except GoogleInvalidRequestError as exc:
            if "media" not in payload:
                raise
            if not exc.is_media_rejection:
                logger.warning(
                    "gmb_post_publishing.invalid_request_not_media_related",
                    extra={
                        "gmb_account_id": str(account.id),
                        "http_status": exc.status_code,
                        "google_status": exc.google_status,
                        "field_paths": list(exc.field_paths),
                    },
                )
                raise
            logger.warning(
                "gmb_post_publishing.media_rejected_retrying_text_only",
                extra={
                    "gmb_account_id": str(account.id),
                    "http_status": exc.status_code,
                    "google_status": exc.google_status,
                    "field_paths": list(exc.field_paths),
                },
            )
            text_only = {k: v for k, v in payload.items() if k != "media"}
            return await self._create_local_post_with_retry(account, location_resource, text_only), True

    async def _create_local_post_with_retry(self, account, location_resource: str, payload: dict) -> dict:
        """One 401-triggered forced-refresh-and-retry, exactly mirroring
        `ReviewSyncService._fetch_page`'s established pattern (GMB-6 Step
        12 — reuse the existing token mechanism)."""
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.create_local_post(
                access_token=access_token, location_resource=location_resource, post=payload
            )
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_post_publishing.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.create_local_post(
            access_token=access_token, location_resource=location_resource, post=payload
        )

    async def _fetch_local_post_with_retry(self, account, post_resource: str) -> dict:
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.get_local_post(access_token=access_token, post_resource=post_resource)
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_post_publishing.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.get_local_post(access_token=access_token, post_resource=post_resource)

    # ------------------------------------------------------------------
    # GMB-12H-1: explicit owner actions on the LIVE Google post. Never
    # `create_local_post`; only the stored resource id is ever addressed.
    # ------------------------------------------------------------------
    async def google_update(
        self,
        *,
        user_id: uuid.UUID,
        post_id: uuid.UUID,
        title: str | None,
        body: str,
        cta_text: str | None,
        cta_action_type: str | None = None,
        cta_url: str | None = None,
    ) -> GmbPostGenerationAttempt:
        """Approve the supplied content AND apply it in place to the post's
        existing Google resource (see the module docstring). Local fields
        change only after Google confirms the update."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=None
        )
        try:
            self._require_live_google_post(post, action="updated")
            if post.post_type != GmbPostType.UPDATE:
                raise _action_error(
                    ValidationException,
                    "Only Update posts can be updated on Google",
                    GoogleActionReason.UNSUPPORTED_POST_TYPE,
                )
            for ok, reason, label in (
                (*validate_edited_post_body(body, max_chars=self._settings.gmb_post_ai_output_max_chars), "post body"),
                (*validate_edited_optional_field(title, max_chars=_TITLE_MAX_CHARS), "post title"),
                (*validate_edited_optional_field(cta_text, max_chars=_CTA_MAX_CHARS), "CTA text"),
                (*validate_structured_cta(cta_action_type, cta_url), "structured CTA"),
            ):
                if not ok:
                    raise _action_error(
                        ValidationException, f"Invalid {label} ({reason})", GoogleActionReason.INVALID_CONTENT
                    )
            account = await self._live_post_account(post)
            resource_id = post.google_post_resource_id
            expires_at = post.google_post_content_expires_at

            fields: dict = {"summary": body}
            update_mask = ["summary"]
            new_cta = _build_cta_payload(cta_action_type, cta_url)
            if new_cta is not None or post.approved_cta_action_type is not None:
                # set, changed or removed: a masked-but-absent field is cleared
                update_mask.append("callToAction")
                if new_cta is not None:
                    fields["callToAction"] = new_cta

            await self._audit(post, user_id, GmbPostGoogleAction.GOOGLE_UPDATE, GmbPostGoogleActionOutcome.REQUESTED,
                              resource_id=resource_id, expires_at=expires_at)
            await self._db.commit()

            try:
                result = await self._patch_local_post_with_retry(account, resource_id, fields, update_mask)
            except ExternalServiceException as exc:
                raise await self._action_failed(
                    post, user_id, GmbPostGoogleAction.GOOGLE_UPDATE, exc,
                    resource_id=resource_id, expires_at=expires_at,
                )

            if (
                result.get("state") == "REJECTED"
                or result.get("summary") != body
                or not _cta_matches_approved(cta_action_type, cta_url, result.get("callToAction"))
            ):
                raise await self._action_failed(
                    post, user_id, GmbPostGoogleAction.GOOGLE_UPDATE, None,
                    resource_id=resource_id, expires_at=expires_at,
                    reason=GoogleActionReason.GOOGLE_RESPONSE_MISMATCH,
                    message="Google did not confirm the update as submitted; it is safe to try again",
                )

            now = utcnow()
            post.edited_title = post.approved_title = title
            post.edited_body = post.approved_body = body
            post.edited_cta_text = post.approved_cta_text = cta_text
            post.edited_cta_action_type = post.approved_cta_action_type = cta_action_type
            post.edited_cta_url = post.approved_cta_url = cta_url
            post.edited_at = post.approved_at = now
            post.google_updated_at = now
            await self._attempts.save(post)
            await self._audit(post, user_id, GmbPostGoogleAction.GOOGLE_UPDATE, GmbPostGoogleActionOutcome.SUCCEEDED,
                              resource_id=resource_id, expires_at=expires_at)
            await self._db.commit()
            logger.info("gmb_post_publishing.google_updated", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    async def google_unpublish(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        """Delete the post's exact Google resource (a Google 404 counts as
        deleted) and only then mark it UNPUBLISHED. Idempotent."""
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=None
        )
        try:
            if post.workflow_status == GmbPostWorkflowStatus.UNPUBLISHED.value:
                await self._audit(post, user_id, GmbPostGoogleAction.GOOGLE_DELETE,
                                  GmbPostGoogleActionOutcome.SUCCEEDED, reason=GoogleActionReason.ALREADY_UNPUBLISHED)
                await self._db.commit()
                return post
            self._require_live_google_post(post, action="unpublished")
            account = await self._live_post_account(post)
            resource_id = post.google_post_resource_id
            expires_at = post.google_post_content_expires_at

            await self._audit(post, user_id, GmbPostGoogleAction.GOOGLE_DELETE, GmbPostGoogleActionOutcome.REQUESTED,
                              resource_id=resource_id, expires_at=expires_at)
            await self._db.commit()

            note = None
            try:
                await self._delete_local_post_with_retry(account, resource_id)
            except GoogleResourceNotFoundError:
                note = GoogleActionReason.GOOGLE_ALREADY_DELETED  # already gone: the goal is met
            except ExternalServiceException as exc:
                raise await self._action_failed(
                    post, user_id, GmbPostGoogleAction.GOOGLE_DELETE, exc,
                    resource_id=resource_id, expires_at=expires_at,
                )

            post.workflow_status = GmbPostWorkflowStatus.UNPUBLISHED.value
            post.google_deleted_at = utcnow()
            post.google_post_resource_id = None
            post.google_post_content_expires_at = None
            await self._attempts.save(post)
            await self._audit(post, user_id, GmbPostGoogleAction.GOOGLE_DELETE, GmbPostGoogleActionOutcome.SUCCEEDED,
                              resource_id=resource_id, expires_at=expires_at, reason=note)
            await self._db.commit()
            logger.info("gmb_post_publishing.google_unpublished", extra={"post_id": str(post.id), "note": note})
            return post
        finally:
            if should_release:
                await self._release_lock(lock_key)

    def _require_live_google_post(self, post: GmbPostGenerationAttempt, *, action: str) -> None:
        if post.workflow_status != GmbPostWorkflowStatus.PUBLISHED.value:
            raise _action_error(
                ConflictException,
                f"Only a published post can be {action} on Google",
                GoogleActionReason.NOT_PUBLISHED,
            )
        if not post.google_post_resource_id:
            raise _action_error(
                ConflictException,
                "This post is no longer linked to its Google post (the link is kept for 30 days after "
                "publishing), so it cannot be changed from Sendlo; manage it on Google Business Profile",
                GoogleActionReason.GOOGLE_LINK_UNAVAILABLE,
            )

    async def _live_post_account(self, post: GmbPostGenerationAttempt):
        location = await self._locations.get_by_id(post.gmb_location_id, now=utcnow())
        if location is None:
            raise _action_error(
                ConflictException, "This post's location is no longer available", GoogleActionReason.LOCATION_UNAVAILABLE
            )
        if location.google_location_resource and not post.google_post_resource_id.startswith(
            f"{location.google_location_resource}/localPosts/"
        ):
            # never act on a resource that is not a Local Post of this location
            raise _action_error(
                ConflictException,
                "This post is not linked to a Google post of its location",
                GoogleActionReason.GOOGLE_LINK_UNAVAILABLE,
            )
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise _action_error(
                ConflictException,
                "Google account is not connected; reconnect before changing this post",
                GoogleActionReason.ACCOUNT_DISCONNECTED,
            )
        return account

    async def _audit(
        self, post, user_id, action, outcome, *, resource_id=None, expires_at=None, reason=None, safe_error=None
    ) -> None:
        await self._actions.record(
            user_id=user_id,
            post_id=post.id,
            google_post_resource_id=resource_id,
            google_resource_expires_at=expires_at,
            action=action.value,
            outcome=outcome.value,
            reason=reason,
            safe_error=safe_error,
        )

    async def _action_failed(
        self, post, user_id, action, exc, *, resource_id, expires_at, reason=None, message=None
    ) -> Exception:
        """Record a FAILED outcome (committed) and return the exception to
        raise. Local post state is never changed by a failure. Only the
        classified message is stored — never Google's raw response text."""
        if reason is None:
            reason, message = next((r, m) for cls, r, m in _GOOGLE_FAILURES if isinstance(exc, cls))
        await self._audit(post, user_id, action, GmbPostGoogleActionOutcome.FAILED,
                          resource_id=resource_id, expires_at=expires_at, reason=reason, safe_error=message)
        await self._db.commit()
        logger.warning(
            "gmb_post_publishing.google_action_failed",
            extra={"post_id": str(post.id), "action": action.value, "reason": reason},
        )
        if reason == GoogleActionReason.GOOGLE_POST_NOT_FOUND:
            return _action_error(
                ConflictException,
                f"{message}; unpublish it in Sendlo to record that it is gone",
                reason,
            )
        if isinstance(exc, GoogleOAuthGrantInvalidError):
            # 409 + GOOGLE_AUTH_FAILED (the account was already retired by
            # `GmbOAuthService._refresh`), not the generic 502.
            return GoogleOAuthGrantInvalidError(
                message,
                grant_type=exc.grant_type,
                errors=[{"code": GoogleOAuthGrantInvalidError.error_code, "message": message, "reason": reason}],
            )
        return _action_error(ExternalServiceException, message, reason)

    async def _patch_local_post_with_retry(self, account, post_resource: str, fields: dict, update_mask: list[str]) -> dict:
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.patch_local_post(
                access_token=access_token, post_resource=post_resource, fields=fields, update_mask=update_mask
            )
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_post_publishing.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.patch_local_post(
            access_token=access_token, post_resource=post_resource, fields=fields, update_mask=update_mask
        )

    async def _delete_local_post_with_retry(self, account, post_resource: str) -> None:
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._google.delete_local_post(access_token=access_token, post_resource=post_resource)
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_post_publishing.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )
        access_token = await self._oauth.force_refresh_access_token(account)
        return await self._google.delete_local_post(access_token=access_token, post_resource=post_resource)

    async def _mark_published(
        self, post: GmbPostGenerationAttempt, *, media_status: str | None = None
    ) -> GmbPostGenerationAttempt:
        post.workflow_status = GmbPostWorkflowStatus.PUBLISHED.value
        post.published_at = utcnow()
        post.publish_error = None
        post.google_media_status = media_status
        post.google_create_started_at = None  # outcome recorded
        await self._attempts.save(post)
        await self._db.commit()
        logger.info("gmb_post_publishing.published", extra={"post_id": str(post.id)})
        return post

    async def _fail_publish(
        self, post: GmbPostGenerationAttempt, *, error: str, cause: Exception | None = None
    ) -> GmbPostGenerationAttempt:
        """DEFINITIVE failure only — see the module docstring's
        `PUBLISH_FAILED` vs `PUBLISH_UNKNOWN` distinction (GMB-6 FIX-A).
        Always safe to retry via the normal publish endpoint.

        A dead refresh grant (`cause` is `GoogleOAuthGrantInvalidError`) is
        raised as 409 GOOGLE_AUTH_FAILED (reconnect required) instead of the
        generic 502; both are `ExternalServiceException`s for every caller."""
        post.workflow_status = GmbPostWorkflowStatus.PUBLISH_FAILED.value
        post.publish_error = error
        post.google_create_started_at = None  # a definitive outcome is recorded
        await self._attempts.save(post)
        await self._db.commit()
        logger.warning("gmb_post_publishing.failed", extra={"post_id": str(post.id), "error": error})
        message = f"Publishing the post failed: {error}"
        if isinstance(cause, GoogleOAuthGrantInvalidError):
            raise GoogleOAuthGrantInvalidError(
                message,
                grant_type=cause.grant_type,
                errors=[{"code": GoogleOAuthGrantInvalidError.error_code, "message": message,
                         "reason": GoogleActionReason.GOOGLE_AUTH_FAILED}],
            )
        raise ExternalServiceException(message)

    async def _mark_unknown(self, post: GmbPostGenerationAttempt, *, error: str) -> GmbPostGenerationAttempt:
        """GMB-6 FIX-A: an AMBIGUOUS outcome — Google may have created the
        post despite this attempt reporting failure. Deliberately NEVER
        downgraded to `PUBLISH_FAILED` (that would make it retryable via
        the normal publish endpoint, risking a duplicate Google post) —
        see `_PUBLISHABLE_WORKFLOW_STATES`'s own comment for the primary
        duplicate-prevention invariant this state exists to enforce."""
        post.workflow_status = GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value
        post.publish_error = error
        await self._attempts.save(post)
        await self._db.commit()
        logger.warning("gmb_post_publishing.unknown_outcome", extra={"post_id": str(post.id), "error": error})
        raise ExternalServiceException(f"Publishing the post failed: {error}")
