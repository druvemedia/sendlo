"""GMB-12I-1: owner-triggered resolution of a PUBLISH_UNKNOWN Local Post.

A PUBLISH_UNKNOWN post never has a Google resource id (the create's outcome
was ambiguous), so the existing id-based reconciliation cannot help, and
Google offers no idempotency key. This module is the ONE place allowed to
read a location's Local Post list, and only for this explicit, owner-
triggered check. It never creates, patches or deletes a Google post, never
runs in the background, and never retries a create.

--- verify_publication ---
Refused (409) unless the post is PUBLISH_UNKNOWN, has a create-attempt
marker (`google_create_started_at`, which `_mark_unknown` keeps), and at
least `gmb_post_verify_min_age_seconds` have passed since that marker
(Google may still be processing). Then, under the per-post lock shared with
publish/edit, it lists the location's posts (bounded) and applies ONE
deterministic predicate — every condition must hold, no normalisation, no
similarity, no "first/newest/closest" choice:

  1. resource name is a Local Post of THIS location;
  2. topicType == STANDARD;
  3. state in {LIVE, PROCESSING} (REJECTED and anything else excluded);
  4. summary == the post's approved_body, byte-for-byte;
  5. createTime inside [marker - before, marker + after];
  6. callToAction equals the approved CTA exactly (absent when none approved);
  7. media is empty, or exactly one PHOTO when the post had an image
     (the 10E text-only fallback may have dropped it); empty otherwise;
  8. the name is not linked to any other Sendlo post.

Exactly one survivor -> GET it, re-apply the predicate to the fresh
resource, then link it (expiry = Google createTime + retention days, never
now + retention), set published_at from createTime, record the media
status, clear the crash marker and move the post to PUBLISHED. If that
expiry has already passed the post still becomes PUBLISHED but the id is
not kept (FOUND_EXPIRED). Zero -> NOT_FOUND, two or more -> AMBIGUOUS, any
Google error or an incomplete (bounded) scan -> FAILED: all three leave the
post PUBLISH_UNKNOWN with its marker intact. The link is taken under a
transaction-scoped advisory lock on the resource name, re-checking that no
other Sendlo post holds it, so one Google post can never belong to two
Sendlo posts.

Why the window is [marker - 2 min, marker + 5 min]: the marker is committed
immediately BEFORE the (single) create call; Google's createTime is set when
Google accepts it. The longest legitimate gap is one 401 token refresh plus
the two create attempts the publisher can make (media-rejected text-only
retry), each bounded by the 15 s HTTP timeouts — well under 5 minutes. The
2 minutes before covers clock skew between Sendlo and Google. Anything
outside is not a create Sendlo could have made at that attempt.

--- mark_not_published ---
Only for PUBLISH_UNKNOWN, only with an explicit confirmation, and only while
the LATEST completed verification is a NOT_FOUND from within
`gmb_post_mark_not_published_window_seconds`. Moves the post to
PUBLISH_FAILED and clears the crash marker so the EXISTING owner retry-
publish path applies; it never publishes anything itself.

Every request and outcome is recorded in `gmb_post_google_actions`
(VERIFY_PUBLICATION / MARK_NOT_PUBLISHED). The Google resource id is never
returned to the client and unrelated Google posts' content is never stored.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    GmbPostGoogleAction as A,
    GmbPostGoogleActionOutcome as OUT,
    GmbPostImageStatus,
    GmbPostWorkflowStatus as W,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_google_action import GmbPostGoogleActionRecord
from app.repositories.gmb_post_google_action_repository import GmbPostGoogleActionRepository
from app.services.gmb_post_publishing_service import (
    _GOOGLE_FAILURES,
    GmbPostPublishingService,
    GoogleActionReason,
    _action_error,
)
from app.services.google_client import GoogleAuthExpiredError, GoogleBusinessProfileClient
from app.services.image.media_eligibility import (
    MEDIA_ATTACHED,
    MEDIA_UNCONFIRMED,
    TEXT_ONLY_NO_IMAGE,
    media_confirmed_by_google,
)
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_publication_verification")


class PublicationCheck:
    """Stable `reason` codes of a completed VERIFY_PUBLICATION, plus FAILED."""

    FOUND_LINKED = "FOUND_LINKED"
    FOUND_EXPIRED = "FOUND_EXPIRED"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS = "AMBIGUOUS"
    FAILED = "FAILED"


class VerificationReason:
    """409 / 422 reasons for refused requests, and FAILED sub-reasons."""

    NOT_PUBLISH_UNKNOWN = "NOT_PUBLISH_UNKNOWN"
    NO_PUBLISH_ATTEMPT_TIME = "NO_PUBLISH_ATTEMPT_TIME"
    TOO_EARLY = "TOO_EARLY"
    NO_RECENT_NOT_FOUND = "NO_RECENT_NOT_FOUND"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    LIST_INCOMPLETE = "LIST_INCOMPLETE"
    STATE_CHANGED = "STATE_CHANGED"


ACCEPTABLE_STATES = frozenset({"LIVE", "PROCESSING"})


def parse_google_time(value: object) -> datetime | None:
    """RFC 3339 (`2026-10-04T16:49:53.123456789Z`, offsets allowed) -> aware
    UTC datetime; fractional digits beyond microseconds are truncated. Any
    unparseable value is `None` (the candidate is then excluded)."""
    if not isinstance(value, str) or not value:
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    if "." in raw:
        head, rest = raw.split(".", 1)
        digits = ""
        for ch in rest:
            if not ch.isdigit():
                break
            digits += ch
        raw = f"{head}.{digits[:6].ljust(6, '0')}{rest[len(digits):]}" if digits else head + rest
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _cta_exact(post: GmbPostGenerationAttempt, returned: object) -> bool:
    action, url = post.approved_cta_action_type, post.approved_cta_url
    if action is None:
        return not returned  # absent / empty only
    if not isinstance(returned, dict) or returned.get("actionType") != action:
        return False
    returned_url = returned.get("url")
    if action == "CALL":
        return not returned_url
    return returned_url == url


def _media_expected(post: GmbPostGenerationAttempt, media: object) -> bool:
    items = media or []
    if not isinstance(items, list):
        return False
    if not items:
        return True  # text-only (or the 10E media-rejected fallback)
    if post.image_status != GmbPostImageStatus.SUCCEEDED.value:
        return False  # Sendlo never sent media for this post
    return len(items) == 1 and isinstance(items[0], dict) and items[0].get("mediaFormat") == "PHOTO"


def candidate_matches(
    candidate: dict,
    *,
    post: GmbPostGenerationAttempt,
    location_resource: str,
    window_start: datetime,
    window_end: datetime,
    linked_elsewhere: set[str],
) -> bool:
    """THE predicate (see the module docstring). Pure and order-independent."""
    name = candidate.get("name")
    if not isinstance(name, str) or not name.startswith(f"{location_resource}/localPosts/"):
        return False
    if name in linked_elsewhere:
        return False
    if candidate.get("topicType") != "STANDARD":
        return False
    if candidate.get("state") not in ACCEPTABLE_STATES:
        return False
    if post.approved_body is None or candidate.get("summary") != post.approved_body:
        return False
    created = parse_google_time(candidate.get("createTime"))
    if created is None or not (window_start <= created <= window_end):
        return False
    if not _cta_exact(post, candidate.get("callToAction")):
        return False
    return _media_expected(post, candidate.get("media"))


@dataclass
class VerificationResult:
    outcome: str  # FOUND_LINKED | FOUND_EXPIRED | NOT_FOUND | AMBIGUOUS | FAILED
    reason: str | None  # set for FAILED
    post_id: uuid.UUID  # callers re-read the post: it may have been rolled back / changed


class GmbPostPublicationVerificationService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        publishing: GmbPostPublishingService,
        google_client: GoogleBusinessProfileClient,
        action_repo: GmbPostGoogleActionRepository | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._pub = publishing
        self._google = google_client
        self._actions = action_repo or GmbPostGoogleActionRepository(db)

    # ------------------------------------------------------------------ reads
    async def latest_check(self, post_id: uuid.UUID) -> GmbPostGoogleActionRecord | None:
        """The latest COMPLETED verification (REQUESTED rows ignored)."""
        R = GmbPostGoogleActionRecord
        return await self._db.scalar(
            select(R)
            .where(R.post_id == post_id, R.action == A.VERIFY_PUBLICATION.value, R.outcome != OUT.REQUESTED.value)
            .order_by(R.created_at.desc(), R.id.desc())
            .limit(1)
        )

    def recent_not_found(self, check: GmbPostGoogleActionRecord | None, *, now: datetime | None = None) -> bool:
        now = now or utcnow()
        window = timedelta(seconds=self._settings.gmb_post_mark_not_published_window_seconds)
        return (
            check is not None
            and check.outcome == OUT.SUCCEEDED.value
            and check.reason == PublicationCheck.NOT_FOUND
            and check.created_at >= now - window
        )

    # ----------------------------------------------------------------- verify
    async def verify_publication(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> VerificationResult:
        post, lock_key, should_release = await self._pub._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=None
        )
        try:
            self._require_unknown(post)
            marker = post.google_create_started_at
            if marker is None:
                raise _action_error(
                    ConflictException,
                    "This post has no recorded publish attempt time, so it can't be checked automatically",
                    VerificationReason.NO_PUBLISH_ATTEMPT_TIME,
                )
            now = utcnow()
            ready_at = marker + timedelta(seconds=self._settings.gmb_post_verify_min_age_seconds)
            if now < ready_at:
                raise _action_error(
                    ConflictException,
                    "Google may still be processing this post; check again in a few minutes",
                    VerificationReason.TOO_EARLY,
                )
            account, location = await self._account_and_location(post)

            await self._audit(post.id, user_id, A.VERIFY_PUBLICATION, OUT.REQUESTED)
            await self._db.commit()

            try:
                posts, complete = await self._list_all(account, location.google_location_resource)
            except ExternalServiceException as exc:
                return await self._failed(post.id, user_id, exc)
            if not complete:
                return await self._failed(post.id, user_id, None, reason=VerificationReason.LIST_INCOMPLETE)

            window_start = marker - timedelta(seconds=self._settings.gmb_post_verify_window_before_seconds)
            window_end = marker + timedelta(seconds=self._settings.gmb_post_verify_window_after_seconds)
            names = [p["name"] for p in posts if isinstance(p.get("name"), str)]
            linked = await self._linked_elsewhere(post.id, names)
            survivors = [
                p for p in posts
                if candidate_matches(p, post=post, location_resource=location.google_location_resource,
                                     window_start=window_start, window_end=window_end, linked_elsewhere=linked)
            ]
            if not survivors:
                return await self._completed(post.id, user_id, PublicationCheck.NOT_FOUND)
            if len(survivors) > 1:
                return await self._completed(post.id, user_id, PublicationCheck.AMBIGUOUS)

            name = survivors[0]["name"]
            try:
                fresh = await self._pub._fetch_local_post_with_retry(account, name)
            except ExternalServiceException as exc:
                return await self._failed(post.id, user_id, exc)
            if fresh.get("name") != name or not candidate_matches(
                fresh, post=post, location_resource=location.google_location_resource,
                window_start=window_start, window_end=window_end, linked_elsewhere=set(),
            ):
                return await self._failed(post.id, user_id, None, reason=GoogleActionReason.GOOGLE_RESPONSE_MISMATCH)
            return await self._link(post, user_id, fresh)
        finally:
            if should_release:
                await self._pub._release_lock(lock_key)

    async def _link(self, post: GmbPostGenerationAttempt, user_id: uuid.UUID, resource: dict) -> VerificationResult:
        post_id = post.id  # `post` expires on any rollback below; never touch it afterwards
        name = resource["name"]
        created = parse_google_time(resource.get("createTime"))
        # One Google post can never belong to two Sendlo posts: serialise on the
        # resource name for this transaction and re-check under it.
        await self._db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:n, 0))"), {"n": name})
        row = await self._pub._attempts.lock_for_update(post_id)
        if row is None or row.workflow_status != W.PUBLISH_UNKNOWN.value:
            await self._db.rollback()
            return await self._failed(post_id, user_id, None, reason=VerificationReason.STATE_CHANGED)
        if await self._linked_elsewhere(post_id, [name]):
            await self._db.rollback()
            return await self._completed(post_id, user_id, PublicationCheck.AMBIGUOUS)

        expires = created + timedelta(days=self._settings.gmb_post_content_retention_days)
        expired = expires <= utcnow()
        row.workflow_status = W.PUBLISHED.value
        row.published_at = created
        row.publish_error = None
        row.google_create_started_at = None
        row.google_post_resource_id = None if expired else name
        row.google_post_content_expires_at = None if expired else expires
        if media_confirmed_by_google(resource.get("media")):
            row.google_media_status = MEDIA_ATTACHED
        elif row.image_status == GmbPostImageStatus.SUCCEEDED.value:
            row.google_media_status = MEDIA_UNCONFIRMED
        else:
            row.google_media_status = TEXT_ONLY_NO_IMAGE
        await self._pub._attempts.save(row)
        reason = PublicationCheck.FOUND_EXPIRED if expired else PublicationCheck.FOUND_LINKED
        await self._audit(post_id, user_id, A.VERIFY_PUBLICATION, OUT.SUCCEEDED, reason=reason,
                          resource_id=None if expired else name, expires_at=None if expired else expires)
        await self._db.commit()
        logger.info("post_publication_verified", extra={"post_id": str(post_id), "outcome": reason})
        return VerificationResult(reason, None, post_id)

    # -------------------------------------------------------- mark not published
    async def mark_not_published(self, *, user_id: uuid.UUID, post_id: uuid.UUID, confirm: bool) -> GmbPostGenerationAttempt:
        if confirm is not True:
            raise _action_error(
                ValidationException, "Confirm that the post is not on Google first", VerificationReason.CONFIRMATION_REQUIRED
            )
        post, lock_key, should_release = await self._pub._locked_post(
            user_id=user_id, post_id=post_id, allowed_statuses=None
        )
        try:
            self._require_unknown(post)
            if not self.recent_not_found(await self.latest_check(post.id)):
                raise _action_error(
                    ConflictException,
                    "Check Google again first — this needs a recent check that found no matching post",
                    VerificationReason.NO_RECENT_NOT_FOUND,
                )
            previous = post.publish_error
            post.workflow_status = W.PUBLISH_FAILED.value
            post.google_create_started_at = None  # the existing retry path now creates normally
            post.publish_error = (
                "Not found on Google during a recent check; marked as not published by you. "
                "Publishing again creates a new Google post."
            )
            await self._pub._attempts.save(post)
            await self._audit(post.id, user_id, A.MARK_NOT_PUBLISHED, OUT.SUCCEEDED, reason="OWNER_CONFIRMED",
                              safe_error=f"previous: {previous}" if previous else None)
            await self._db.commit()
            logger.info("post_marked_not_published", extra={"post_id": str(post.id)})
            return post
        finally:
            if should_release:
                await self._pub._release_lock(lock_key)

    # ---------------------------------------------------------------- helpers
    def _require_unknown(self, post: GmbPostGenerationAttempt) -> None:
        if post.workflow_status != W.PUBLISH_UNKNOWN.value:
            raise _action_error(
                ConflictException,
                "Only a post whose publish outcome is unknown can be checked this way",
                VerificationReason.NOT_PUBLISH_UNKNOWN,
            )

    async def _account_and_location(self, post: GmbPostGenerationAttempt):
        location = await self._pub._locations.get_by_id(post.gmb_location_id, now=utcnow())
        if location is None or location.google_location_resource is None:
            raise _action_error(
                ConflictException, "This post's location is no longer available", GoogleActionReason.LOCATION_UNAVAILABLE
            )
        account = await self._pub._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise _action_error(
                ConflictException,
                "Google account is not connected; reconnect before checking this post",
                GoogleActionReason.ACCOUNT_DISCONNECTED,
            )
        return account, location

    async def _list_all(self, account, location_resource: str) -> tuple[list[dict], bool]:
        """Bounded: at most `max_pages` pages. Returns (posts, complete)."""
        token = await self._pub._oauth.get_valid_access_token(account)
        refreshed = False
        posts: list[dict] = []
        page_token: str | None = None
        for _ in range(self._settings.gmb_post_verify_max_pages):
            try:
                page, page_token = await self._google.list_local_posts(
                    access_token=token, location_resource=location_resource,
                    page_size=self._settings.gmb_post_verify_page_size, page_token=page_token,
                )
            except GoogleAuthExpiredError:
                if refreshed:
                    raise
                refreshed = True  # one forced refresh, same convention as every other Google read
                token = await self._pub._oauth.force_refresh_access_token(account)
                page, page_token = await self._google.list_local_posts(
                    access_token=token, location_resource=location_resource,
                    page_size=self._settings.gmb_post_verify_page_size, page_token=page_token,
                )
            posts.extend(page)
            if not page_token:
                return posts, True
        return posts, False

    async def _linked_elsewhere(self, post_id: uuid.UUID, names: list[str]) -> set[str]:
        if not names:
            return set()
        P = GmbPostGenerationAttempt
        rows = await self._db.scalars(
            select(P.google_post_resource_id).where(P.google_post_resource_id.in_(names), P.id != post_id)
        )
        return {r for r in rows if r}

    async def _audit(self, post_id, user_id, action, outcome, *, reason=None, safe_error=None, resource_id=None, expires_at=None):
        await self._actions.record(
            user_id=user_id, post_id=post_id, google_post_resource_id=resource_id,
            google_resource_expires_at=expires_at, action=action.value, outcome=outcome.value,
            reason=reason, safe_error=safe_error,
        )

    async def _completed(self, post_id, user_id, outcome: str) -> VerificationResult:
        await self._audit(post_id, user_id, A.VERIFY_PUBLICATION, OUT.SUCCEEDED, reason=outcome)
        await self._db.commit()
        logger.info("post_publication_verified", extra={"post_id": str(post_id), "outcome": outcome})
        return VerificationResult(outcome, None, post_id)

    async def _failed(self, post_id, user_id, exc: Exception | None, *, reason: str | None = None) -> VerificationResult:
        """Google error / incomplete scan / changed state: the post stays as it is,
        nothing is inferred. Only the classified message is stored."""
        message = None
        if reason is None:
            reason, message = next((r, m) for cls, r, m in _GOOGLE_FAILURES if isinstance(exc, cls))
        await self._audit(post_id, user_id, A.VERIFY_PUBLICATION, OUT.FAILED, reason=reason, safe_error=message)
        await self._db.commit()
        logger.warning("post_publication_verification_failed", extra={"post_id": str(post_id), "reason": reason})
        return VerificationResult(PublicationCheck.FAILED, reason, post_id)

