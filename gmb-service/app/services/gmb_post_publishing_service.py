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
from app.models.enums import GmbPostGenerationStatus, GmbPostType, GmbPostWorkflowStatus
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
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
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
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

_TITLE_MAX_CHARS = 255
_CTA_MAX_CHARS = 255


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

            post.edited_title = title
            post.edited_body = body
            post.edited_cta_text = cta_text
            post.edited_cta_action_type = cta_action_type
            post.edited_cta_url = cta_url
            post.edited_at = utcnow()
            post.workflow_status = GmbPostWorkflowStatus.EDITED.value
            post.google_post_resource_id = None
            post.google_post_content_expires_at = None
            await self._attempts.save(post)
            await self._db.commit()
            logger.info("gmb_post_publishing.edited", extra={"post_id": str(post.id)})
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
        post, lock_key, should_release = await self._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=_PUBLISHABLE_WORKFLOW_STATES
        )
        try:
            if post.workflow_status == GmbPostWorkflowStatus.PUBLISHED.value:
                # Idempotent short-circuit — no further Google call.
                return post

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

            try:
                result = await self._create_local_post_with_retry(
                    account, location.google_location_resource, payload
                )
            except (
                GoogleAuthExpiredError,
                GooglePermissionDeniedError,
                GoogleResourceNotFoundError,
                GoogleRateLimitedError,
            ) as exc:
                # DEFINITIVE: Google explicitly rejected the request (or a
                # 401 still failed after exactly one refresh+retry) —
                # never ambiguous, always safe to retry.
                return await self._fail_publish(post, error=str(exc)[:1000])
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

            return await self._mark_published(post)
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
        except (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleRateLimitedError) as exc:
            return await self._fail_publish(post, error=str(exc)[:1000])
        except ExternalServiceException as exc:
            return await self._fail_publish(
                post, error=f"Could not verify a previous publish attempt: {exc}"[:1000]
            )

        if existing.get("summary") == approved_body and existing.get("state") != "REJECTED":
            return await self._mark_published(post)
        # Materially different (or rejected) — never silently create a
        # duplicate; the owner must edit + re-approve to try again.
        return await self._fail_publish(
            post,
            error="A previously created Google post no longer matches the approved content; "
            "edit and re-approve to publish a new version",
        )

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

    async def _mark_published(self, post: GmbPostGenerationAttempt) -> GmbPostGenerationAttempt:
        post.workflow_status = GmbPostWorkflowStatus.PUBLISHED.value
        post.published_at = utcnow()
        post.publish_error = None
        await self._attempts.save(post)
        await self._db.commit()
        logger.info("gmb_post_publishing.published", extra={"post_id": str(post.id)})
        return post

    async def _fail_publish(self, post: GmbPostGenerationAttempt, *, error: str) -> GmbPostGenerationAttempt:
        """DEFINITIVE failure only — see the module docstring's
        `PUBLISH_FAILED` vs `PUBLISH_UNKNOWN` distinction (GMB-6 FIX-A).
        Always safe to retry via the normal publish endpoint."""
        post.workflow_status = GmbPostWorkflowStatus.PUBLISH_FAILED.value
        post.publish_error = error
        await self._attempts.save(post)
        await self._db.commit()
        logger.warning("gmb_post_publishing.failed", extra={"post_id": str(post.id), "error": error})
        raise ExternalServiceException(f"Publishing the post failed: {error}")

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
