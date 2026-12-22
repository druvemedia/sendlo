"""GMB-10F: one-time scheduling of an APPROVED Local Post — Sendlo-owned.

Flow:   APPROVED post -> `GmbPostSchedule` (SCHEDULED) -> post-schedule-worker
        -> atomic DB claim (PUBLISHING) -> the EXISTING
        `GmbPostPublishingService.publish()` (OAuth, token refresh, 10E media,
        10E-FIX-1 fallback, Google verification, PUBLISH_FAILED/UNKNOWN) ->
        schedule PUBLISHED / FAILED / UNKNOWN.

Nothing is sent to Google before the due time and `scheduledTime` is never
used. This module contains NO Google publishing logic: it validates and stores
the owner's intention, and — at fire time — claims the row, re-checks the
preconditions, delegates, and maps the outcome. One-time only; no recurrence.

--- Owner-facing operations (API) ---
`create` / `reschedule` / `cancel` / `latest_for_post(s)`. Validation (all
against DATABASE time, never the host clock):
  * the post is the caller's (via its location's account), `APPROVED`, `UPDATE`;
  * the location is enabled, its account connected, and its Google location
    resource still present;
  * the IANA zone is valid (request value, else the location's default from
    the business context) and the local time exists (DST gap -> 422; an
    ambiguous fall-back time resolves to the first occurrence);
  * lead time >= `min_lead` (5 min), horizon <= `max_window_days` (30), AND
    never at/after `google_content_expires_at - margin(1h)` (the location
    identifier is cleared at expiry, so publishing would be impossible) AND, if
    the post has a SUCCEEDED thumbnail, never at/after `image expiry - margin`
    (10D deletes it 90 days after generation);
  * a post with a SUCCEEDED thumbnail must have it currently ELIGIBLE (the
    10E pre-flight) — the owner approved an image, so that image is what is
    scheduled (`expects_image`/`image_object_key` snapshot).
Approval is never implied: a GENERATED/EDITED post cannot be scheduled.

--- Fire time (worker) ---
`run_due` claims with a conditional UPDATE (one winner among any number of
workers / racing owner operations), COMMITS the claim, then re-verifies every
precondition (claim still ours, post still APPROVED UPDATE and not
published/unknown, location enabled + account connected + location resource
present, expected image still exactly that image and eligible). A failed
precondition finalises the schedule FAILED with a sanitized reason — it never
silently publishes text-only and never regenerates the image. Otherwise it
calls `publish_scheduled()` and maps the post's recorded outcome:
PUBLISHED -> PUBLISHED, PUBLISH_FAILED -> FAILED (owner-retry only),
PUBLISH_UNKNOWN -> UNKNOWN (never auto-retried).

--- Idempotency (honest) ---
Layers: (1) one active schedule per post (partial unique index); (2) the atomic
claim; (3) the existing 10E crash-window marker / persisted resource id /
PUBLISH_UNKNOWN. Google has no idempotency key, so this is NOT exactly-once:
it is at most one automatic create attempt per approved post, with
owner-mediated recovery after an ambiguous outcome.

--- Stale claims ---
A PUBLISHING row older than the claim TTL (worker died) is taken over under a
new token by exactly one recovering worker, then classified from the post's own
10E state (see `recover_stale`): never a blind retry.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import (
    GmbPostApprovedBy,
    GmbPostGenerationStatus,
    GmbPostImageStatus,
    GmbPostScheduleStatus as S,
    GmbPostType,
    GmbPostWorkflowStatus as W,
)
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_schedule import GmbPostSchedule
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.gmb_post_schedule_repository import ActiveScheduleExists, GmbPostScheduleRepository
from app.services.gmb_post_publishing_service import GmbPostPublishingService
from app.services.image.image_storage import PostImageStore
from app.services.image.media_eligibility import resolve_thumbnail_media
from app.services.post_automation_service import automated_approval_still_authorized
from app.services.schedule_time import resolve_local_time, validate_time_zone
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    ValidationException,
)
from sendlo_shared.event_bus import GmbPostFailedEvent, GmbPostPublishedEvent
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.post_schedule")

# Sanitized, owner-safe messages for fire-time failures (codes are stable).
_MESSAGES = {
    "POST_NOT_APPROVED": "The post is no longer approved, so it was not published",
    "POST_TYPE_UNSUPPORTED": "Only Update posts can be published, so the schedule was not run",
    "LOCATION_DISABLED": "The location is no longer enabled, so the post was not published",
    "ACCOUNT_DISCONNECTED": "The Google account is no longer connected, so the post was not published",
    "OWNERSHIP_CHANGED": (
        "The Google account moved to another Sendlo user after this post was scheduled, so it was not published"
    ),
    "LOCATION_CONTENT_EXPIRED": (
        "Google Business Profile data for this location expired before the scheduled time; "
        "run location discovery again, then publish or schedule the post"
    ),
    "IMAGE_UNAVAILABLE": (
        "The post's image is no longer available, so it was not published without it; "
        "publish it now (text-only is not chosen for you) or edit and re-approve it"
    ),
    "SCHEDULE_INTEGRITY": "The schedule no longer matches its post, so it was not run",
    "CONSENT_REVOKED": (
        "Post automation consent was revoked, so this automatically approved post was not published; "
        "review and approve it yourself to publish it"
    ),
    "AUTOMATION_DISABLED": (
        "Post automation was turned off, so this automatically approved post was not published; "
        "review and approve it yourself to publish it"
    ),
    "CLAIM_ABANDONED": "The scheduler could not start publishing this post; publish it now or schedule it again",
    "CONCURRENT_OPERATION": "Another operation kept this post busy at the scheduled time; publish it now or schedule it again",
    "POST_ALREADY_PUBLISHED": "The post had already been published, so the schedule was not run",
    "POST_PUBLISH_UNKNOWN": "The outcome of an earlier publish attempt is unknown; verify on Google Business Profile",
    "OVERDUE": (
        "The scheduled time passed while publishing was unavailable, so the post was not published late; "
        "publish it now or schedule it again"
    ),
}


def _msg(code: str) -> str:
    return _MESSAGES[code]


class GmbPostScheduleService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        redis_client: RedisClient,
        schedule_repo: GmbPostScheduleRepository,
        attempt_repo: GmbPostGenerationAttemptRepository,
        location_repo: GmbLocationRepository,
        account_repo: GmbAccountRepository,
        context_repo: BusinessContextRepository,
        image_store: PostImageStore | None = None,
        publishing_service: GmbPostPublishingService | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._redis = redis_client
        self._schedules = schedule_repo
        self._attempts = attempt_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._contexts = context_repo
        self._image_store = image_store
        self._publishing = publishing_service

    # ================================================================ helpers
    async def _now(self) -> datetime:
        """The canonical clock: database time."""
        return await self._schedules.db_now()

    def _lock_key(self, post_id: uuid.UUID) -> str:
        return f"gmb-post-publish:{post_id}"  # the SAME per-post lock publish/edit/approve use

    async def _acquire_lock(self, post_id: uuid.UUID) -> tuple[bool, bool]:
        ttl = int(self._settings.gmb_post_ai_chain_timeout_seconds) + int(
            self._settings.gmb_post_publish_lock_ttl_margin_seconds
        )
        try:
            got = await self._redis.acquire_idempotency_lock(self._lock_key(post_id), ttl_seconds=ttl)
            return bool(got), True
        except Exception:  # noqa: BLE001 - fail-open like the publishing service; the DB row lock + CAS back it up
            logger.warning("gmb_post_schedule.lock_backend_unavailable")
            return True, False

    async def _release_lock(self, post_id: uuid.UUID) -> None:
        try:
            await self._redis.release_idempotency_lock(self._lock_key(post_id))
        except Exception:  # noqa: BLE001
            pass

    async def _owned_post(self, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostGenerationAttempt:
        post = await self._attempts.get_owned_by_user(post_id=post_id, user_id=user_id, now=utcnow())
        if post is None or post.status != GmbPostGenerationStatus.SUCCEEDED:
            raise NotFoundException("Generated post not found")
        return post

    # ========================================================= validation
    async def _validated_intent(
        self,
        *,
        post: GmbPostGenerationAttempt,
        scheduled_for_local: str,
        time_zone: str | None,
    ) -> tuple[datetime, str, str, bool, str | None]:
        """Everything both `create` and `reschedule` must enforce. Returns
        `(scheduled_for_utc, time_zone, local, expects_image, image_key)`."""
        s = self._settings
        if post.workflow_status == W.PUBLISHED.value:
            raise ConflictException("This post has already been published and cannot be scheduled")
        if post.workflow_status != W.APPROVED.value:
            raise ConflictException("Only an approved post can be scheduled; approve it first")
        if post.post_type != GmbPostType.UPDATE:
            raise ValidationException("Only Update posts can be scheduled")

        location = await self._locations.get_by_id(post.gmb_location_id, now=utcnow())
        if location is None or not location.enabled:
            raise ConflictException("This location is not enabled")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise ConflictException("The Google account is not connected; reconnect before scheduling")
        if location.google_location_resource is None:
            raise ConflictException(_msg("LOCATION_CONTENT_EXPIRED"))

        zone_name = time_zone
        if zone_name is None:
            context = await self._contexts.get_by_location_id(location.id)
            zone_name = context.time_zone if context else None
            if not zone_name:
                raise ValidationException(
                    "time_zone is required: no default timezone is set for this location"
                )
        validate_time_zone(zone_name)
        resolved = resolve_local_time(scheduled_for_local, zone_name)
        when = resolved.instant_utc

        now = await self._now()
        if when < now + timedelta(seconds=s.gmb_post_schedule_min_lead_seconds):
            minutes = max(1, s.gmb_post_schedule_min_lead_seconds // 60)
            raise ValidationException(f"The scheduled time must be at least {minutes} minutes in the future")
        if when > now + timedelta(days=s.gmb_post_schedule_max_window_days):
            raise ValidationException(
                f"The scheduled time is too far ahead; the maximum is {s.gmb_post_schedule_max_window_days} days"
            )

        expires = location.google_content_expires_at
        if expires is not None:
            latest = expires - timedelta(seconds=s.gmb_post_schedule_location_expiry_margin_seconds)
            if when >= latest:
                raise ValidationException(
                    "Google Business Profile data for this location expires before that time; "
                    "run location discovery again or choose an earlier time "
                    f"(latest allowed: {latest.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%MZ')})"
                )

        expects_image, image_key = False, None
        if post.image_status == GmbPostImageStatus.SUCCEEDED.value:
            decision = await resolve_thumbnail_media(post, store=self._image_store, settings=s)
            if decision.media is None:
                raise ValidationException(
                    "This post's image cannot currently be published, so it cannot be scheduled with it"
                )
            generated = post.image_generated_at or post.created_at
            image_latest = (
                generated
                + timedelta(days=s.gmb_post_image_retention_days)
                - timedelta(seconds=s.gmb_post_schedule_image_expiry_margin_seconds)
            )
            if when >= image_latest:
                raise ValidationException(
                    "This post's image expires before that time; choose an earlier time "
                    f"(latest allowed: {image_latest.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%MZ')})"
                )
            expects_image, image_key = True, post.image_object_key
        return when, resolved.time_zone, resolved.local, expects_image, image_key

    # ============================================================ owner API
    async def create(
        self, *, user_id: uuid.UUID, post_id: uuid.UUID, scheduled_for_local: str, time_zone: str | None
    ) -> GmbPostSchedule:
        await self._owned_post(user_id, post_id)
        acquired, backend_ok = await self._acquire_lock(post_id)
        if backend_ok and not acquired:
            raise ConflictException("A post operation is already in progress for this post")
        try:
            # Serialise with edit / publish-now on the post row, then decide.
            post = await self._attempts.lock_for_update(post_id)
            if post is None:
                raise NotFoundException("Generated post not found")
            if await self._schedules.get_active_for_post(post_id) is not None:
                raise ConflictException("This post already has an active schedule; reschedule or cancel it")
            when, zone, local, expects_image, image_key = await self._validated_intent(
                post=post, scheduled_for_local=scheduled_for_local, time_zone=time_zone
            )
            try:
                row = await self._schedules.insert(
                    post_id=post.id,
                    gmb_location_id=post.gmb_location_id,
                    created_by_user_id=user_id,
                    scheduled_for=when,
                    time_zone=zone,
                    scheduled_for_local=local,
                    expects_image=expects_image,
                    image_object_key=image_key,
                )
            except ActiveScheduleExists:
                raise ConflictException("This post already has an active schedule; reschedule or cancel it") from None
            await self._db.commit()
            logger.info("gmb_post_schedule.created", extra={"post_id": str(post.id), "schedule_id": str(row.id)})
            return row
        finally:
            if backend_ok and acquired:
                await self._release_lock(post_id)

    async def reschedule(
        self,
        *,
        user_id: uuid.UUID,
        post_id: uuid.UUID,
        scheduled_for_local: str,
        time_zone: str | None,
        version: int,
    ) -> GmbPostSchedule:
        await self._owned_post(user_id, post_id)
        acquired, backend_ok = await self._acquire_lock(post_id)
        if backend_ok and not acquired:
            raise ConflictException("A post operation is already in progress for this post")
        try:
            post = await self._attempts.lock_for_update(post_id)
            if post is None:
                raise NotFoundException("Generated post not found")
            current = await self._schedules.get_active_for_post(post_id)
            if current is None:
                latest = await self._schedules.get_latest_for_post(post_id)
                if latest is None:
                    raise NotFoundException("This post has no schedule")
                raise ConflictException(f"This schedule has already ended ({latest.status.lower()}) and cannot be rescheduled")
            if current.status != S.SCHEDULED.value:
                raise ConflictException("This post is already being published by its schedule and cannot be rescheduled")

            when, zone, local, expects_image, image_key = await self._validated_intent(
                post=post, scheduled_for_local=scheduled_for_local, time_zone=time_zone
            )
            ok = await self._schedules.cas_reschedule(
                schedule_id=current.id,
                expected_version=version,
                scheduled_for=when,
                time_zone=zone,
                scheduled_for_local=local,
                expects_image=expects_image,
                image_object_key=image_key,
            )
            if not ok:
                fresh = await self._schedules.get_by_id(current.id)
                if fresh is not None and fresh.status != S.SCHEDULED.value:
                    raise ConflictException(
                        "This schedule can no longer be rescheduled "
                        f"(it is now {fresh.status.lower()}); reload it"
                    )
                raise ConflictException("The schedule was changed by someone else; reload it and try again")
            await self._db.commit()
            logger.info("gmb_post_schedule.rescheduled", extra={"post_id": str(post_id), "schedule_id": str(current.id)})
            return await self._schedules.get_by_id(current.id)
        finally:
            if backend_ok and acquired:
                await self._release_lock(post_id)

    async def cancel(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostSchedule:
        """SCHEDULED -> CANCELLED. Idempotent for an already-CANCELLED schedule;
        409 (never a pretend-success) once the worker has claimed it or it has
        finished. DB-only (a conditional UPDATE) — no Redis dependency."""
        await self._owned_post(user_id, post_id)
        outcome = await self._schedules.cancel_scheduled_for_post(
            post_id, reason="OWNER_CANCELLED", message="Cancelled by the owner"
        )
        if outcome == "cancelled":
            await self._db.commit()
            row = await self._schedules.get_latest_for_post(post_id)
            logger.info("gmb_post_schedule.cancelled", extra={"post_id": str(post_id)})
            return row
        if outcome == "publishing":
            raise ConflictException("This post is already being published by its schedule and cannot be cancelled")
        latest = await self._schedules.get_latest_for_post(post_id)
        if latest is None:
            raise NotFoundException("This post has no schedule")
        if latest.status == S.CANCELLED.value:
            return latest  # idempotent
        raise ConflictException(f"This schedule has already ended ({latest.status.lower()}) and cannot be cancelled")

    # ============================================================== reads
    @staticmethod
    def _visible(schedule: GmbPostSchedule | None) -> GmbPostSchedule | None:
        return None if schedule is None or schedule.status == S.CANCELLED.value else schedule

    async def latest_for_post(self, post_id: uuid.UUID) -> GmbPostSchedule | None:
        return self._visible(await self._schedules.get_latest_for_post(post_id))

    async def latest_for_posts(self, post_ids: list[uuid.UUID]) -> dict[uuid.UUID, GmbPostSchedule]:
        latest = await self._schedules.latest_for_posts(post_ids)
        return {pid: row for pid, row in latest.items() if self._visible(row) is not None}

    async def get_for_owner(self, *, user_id: uuid.UUID, post_id: uuid.UUID) -> GmbPostSchedule:
        await self._owned_post(user_id, post_id)
        row = await self._schedules.get_latest_for_post(post_id)
        if row is None:
            raise NotFoundException("This post has no schedule")
        return row

    # ======================================================== worker: due
    async def run_due(self, schedule_id: uuid.UUID) -> str:
        """Claim + execute one due schedule. Returns a short outcome label
        (for logs/tests): `claim_lost`, `published`, `failed`, `unknown`,
        `requeued`, `left_for_recovery`, ..."""
        grace = timedelta(seconds=self._settings.gmb_post_schedule_overdue_grace_seconds)
        row = await self._schedules.claim(schedule_id, grace=grace)
        # Commit the claim BEFORE any publishing work so it is durable/visible
        # (and any waiting cancel/edit/publish-now sees PUBLISHING).
        await self._db.commit()
        if row is None:
            return "claim_lost"
        try:
            return await self._execute_claimed(row)
        except Exception:  # noqa: BLE001 - the outcome is unknown: leave PUBLISHING for stale recovery
            logger.exception("gmb_post_schedule.execution_crashed", extra={"schedule_id": str(schedule_id)})
            try:
                await self._db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return "left_for_recovery"

    async def _finish(
        self,
        row: GmbPostSchedule,
        status: S,
        *,
        reason: str | None = None,
        message: str | None = None,
        published_at: datetime | None = None,
    ) -> str:
        ok = await self._schedules.finalize(row, status=status.value, reason=reason, message=message, published_at=published_at)
        if ok:
            await self._enqueue_outcome(row, status, reason=reason)
        await self._db.commit()
        if not ok:
            logger.warning("gmb_post_schedule.finalize_lost_claim", extra={"schedule_id": str(row.id)})
            return "claim_lost"
        logger.info(
            "gmb_post_schedule.finished",
            extra={"schedule_id": str(row.id), "status": status.value, "reason": reason},
        )
        return status.value.lower()

    async def _schedule_owner(self, row: GmbPostSchedule, cache: dict | None = None) -> uuid.UUID | None:
        """Unified Notifications Phase 1: who is told about this schedule's outcome. The user who
        scheduled it, and only while they still own the location's Google account (the same rule
        as the XS-01 fire-time check); otherwise nobody."""
        cache = {} if cache is None else cache
        if row.gmb_location_id not in cache:
            location = await self._locations.get_by_id(row.gmb_location_id)
            account = await self._accounts.get_by_id(location.gmb_account_id) if location is not None else None
            cache[row.gmb_location_id] = account.user_id if account is not None else None
        owner = cache[row.gmb_location_id]
        return owner if owner is not None and owner == row.created_by_user_id else None

    async def _enqueue_outcome(
        self, row: GmbPostSchedule, status: S, *, reason: str | None, cache: dict | None = None
    ) -> None:
        """Unified Notifications Phase 1: a terminal schedule outcome, announced through the outbox
        in the transaction that records it. CANCELLED is the owner's own action: not announced."""
        if status not in (S.PUBLISHED, S.FAILED, S.UNKNOWN, S.MISSED):
            return
        owner = await self._schedule_owner(row, cache)
        if owner is None:
            logger.info("gmb_post_schedule.event_skipped_no_owner", extra={"schedule_id": str(row.id)})
            return
        common = {
            "user_id": str(owner),
            "gmb_location_id": str(row.gmb_location_id),
            "post_id": str(row.post_id),
            "schedule_id": str(row.id),
        }
        event = (
            GmbPostPublishedEvent(**common)
            if status == S.PUBLISHED
            else GmbPostFailedEvent(**common, outcome=status.value, reason=reason)
        )
        GmbEventOutboxRepository(self._db).enqueue(event)

    async def _still_ours(self, row: GmbPostSchedule) -> bool:
        cur = await self._schedules.get_by_id(row.id)
        return bool(
            cur is not None
            and cur.status == S.PUBLISHING.value
            and cur.claim_token == row.claim_token
            and cur.version == row.version
        )

    async def _execute_claimed(self, row: GmbPostSchedule) -> str:
        if not await self._still_ours(row):
            return "claim_lost"
        post = await self._attempts.get_by_id(row.post_id)
        if post is None or post.gmb_location_id != row.gmb_location_id:
            return await self._finish(row, S.FAILED, reason="SCHEDULE_INTEGRITY", message=_msg("SCHEDULE_INTEGRITY"))

        state = post.workflow_status
        if state == W.PUBLISHED.value:
            return await self._finish_from_published(row, post)
        if state == W.PUBLISH_UNKNOWN.value:
            return await self._finish(row, S.UNKNOWN, reason="POST_PUBLISH_UNKNOWN", message=_msg("POST_PUBLISH_UNKNOWN"))
        if state != W.APPROVED.value or post.status != GmbPostGenerationStatus.SUCCEEDED:
            return await self._finish(row, S.FAILED, reason="POST_NOT_APPROVED", message=_msg("POST_NOT_APPROVED"))
        if post.post_type != GmbPostType.UPDATE:
            return await self._finish(row, S.FAILED, reason="POST_TYPE_UNSUPPORTED", message=_msg("POST_TYPE_UNSUPPORTED"))
        if post.approved_by == GmbPostApprovedBy.AUTOMATION_RULE.value:
            # GMB-12H-2: the final guard for a SYSTEM approval — the consent that
            # approved it must still be active and automation still on. Owner
            # approvals are never subject to this check.
            withdrawn = await automated_approval_still_authorized(self._db, post, settings=self._settings)
            if withdrawn is not None:
                return await self._finish(row, S.FAILED, reason=withdrawn, message=_msg(withdrawn))

        location = await self._locations.get_by_id(post.gmb_location_id, now=utcnow())  # applies content expiry
        if location is None or not location.enabled:
            return await self._finish(row, S.FAILED, reason="LOCATION_DISABLED", message=_msg("LOCATION_DISABLED"))
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            return await self._finish(row, S.FAILED, reason="ACCOUNT_DISCONNECTED", message=_msg("ACCOUNT_DISCONNECTED"))
        if account.user_id != row.created_by_user_id:  # scheduled by a previous owner (audit XS-01)
            return await self._finish(row, S.FAILED, reason="OWNERSHIP_CHANGED", message=_msg("OWNERSHIP_CHANGED"))
        if location.google_location_resource is None:
            return await self._finish(
                row, S.FAILED, reason="LOCATION_CONTENT_EXPIRED", message=_msg("LOCATION_CONTENT_EXPIRED")
            )
        if row.expects_image and not await self._expected_image_ok(row, post):
            return await self._finish(row, S.FAILED, reason="IMAGE_UNAVAILABLE", message=_msg("IMAGE_UNAVAILABLE"))

        return await self._publish_and_map(row, post, account.user_id)

    async def _expected_image_ok(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt) -> bool:
        """The scheduled image must still be EXACTLY the one approved: same
        key, still SUCCEEDED, object present and eligible (10E pre-flight).
        Never regenerates, never substitutes."""
        if not row.image_object_key or post.image_status != GmbPostImageStatus.SUCCEEDED.value:
            return False
        if post.image_object_key != row.image_object_key:
            return False
        decision = await resolve_thumbnail_media(post, store=self._image_store, settings=self._settings)
        return decision.media is not None

    async def _finish_from_published(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt) -> str:
        # Already PUBLISHED when the claim was made: it was published BEFORE
        # this schedule ran (publish-now cannot succeed while a schedule is
        # PUBLISHING), so nothing is published now.
        return await self._finish(
            row, S.CANCELLED, reason="POST_ALREADY_PUBLISHED", message=_msg("POST_ALREADY_PUBLISHED")
        )

    async def _publish_and_map(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt, user_id: uuid.UUID) -> str:
        """Delegates to the existing publish path and maps the post's own
        recorded outcome. Unexpected exceptions propagate (-> left for
        recovery); they are never guessed into an outcome."""
        if self._publishing is None:  # pragma: no cover - construction error
            raise RuntimeError("publishing service is required to run schedules")
        try:
            await self._publishing.publish_scheduled(user_id=user_id, post_id=post.id)
        except ConflictException:
            return await self._handle_not_started(row, post)
        except ExternalServiceException:
            pass  # `_fail_publish` / `_mark_unknown` already recorded the outcome on the post
        return await self._map_post_outcome(row, post)

    async def _map_post_outcome(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt) -> str:
        post = await self._attempts.get_by_id(post.id)
        state = post.workflow_status if post else None
        if state == W.PUBLISHED.value:
            return await self._finish(row, S.PUBLISHED, published_at=post.published_at or utcnow())
        if state == W.PUBLISH_FAILED.value:
            return await self._finish(row, S.FAILED, reason="PUBLISH_FAILED", message=post.publish_error or "Publishing failed")
        if state == W.PUBLISH_UNKNOWN.value:
            return await self._finish(
                row, S.UNKNOWN, reason="PUBLISH_OUTCOME_UNKNOWN", message=post.publish_error or _msg("POST_PUBLISH_UNKNOWN")
            )
        return "left_for_recovery"  # outcome not recorded: never guess

    async def _handle_not_started(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt) -> str:
        """`publish()` refused to start (lock busy / status changed). Publishing
        provably did not begin iff the post is still APPROVED with no 10E
        create marker and no resource id — only then is a bounded requeue safe."""
        post = await self._attempts.get_by_id(post.id)
        if post.workflow_status in (W.PUBLISHED.value, W.PUBLISH_UNKNOWN.value, W.PUBLISH_FAILED.value):
            return await self._map_post_outcome(row, post)
        return await self._requeue_or_fail(row, post)

    async def _requeue_or_fail(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt, *, fail_reason: str = "CONCURRENT_OPERATION") -> str:
        started = (
            post.workflow_status != W.APPROVED.value
            or post.google_create_started_at is not None
            or post.google_post_resource_id is not None
        )
        if started:
            return "left_for_recovery"
        if row.attempt_count < self._settings.gmb_post_schedule_max_claim_attempts:
            ok = await self._schedules.requeue(row)
            await self._db.commit()
            return "requeued" if ok else "claim_lost"
        return await self._finish(row, S.FAILED, reason=fail_reason, message=_msg(fail_reason))

    # ============================================= worker: sweeps / recovery
    async def mark_overdue(self) -> int:
        missed = await self._schedules.mark_overdue_returning(
            grace=timedelta(seconds=self._settings.gmb_post_schedule_overdue_grace_seconds), message=_msg("OVERDUE")
        )
        owners: dict = {}
        for row in missed:
            await self._enqueue_outcome(row, S.MISSED, reason="OVERDUE", cache=owners)
        await self._db.commit()
        count = len(missed)
        if count:
            logger.warning("gmb_post_schedule.missed", extra={"count": count})
        return count

    async def recover_stale(self, schedule_id: uuid.UUID, old_token: uuid.UUID | None) -> str:
        """Bounded recovery of an abandoned PUBLISHING row. Takes it over
        under a new token (one winner), then decides from the POST's own 10E
        state — never a blind retry:

          PUBLISHED / PUBLISH_UNKNOWN / PUBLISH_FAILED -> mirror it;
          APPROVED + resource id  -> delegate to `publish()` (it reconciles via
                                     the existing Google GET, never creates);
          APPROVED + create marker, no resource id -> delegate: its crash-window
                                     guard records PUBLISH_UNKNOWN -> UNKNOWN;
          APPROVED, neither      -> the claim died before publishing began:
                                     safe bounded requeue (else FAILED);
          anything else          -> FAILED."""
        row = await self._schedules.takeover_stale(
            schedule_id, old_token=old_token, ttl=timedelta(seconds=self._settings.gmb_post_schedule_claim_ttl_seconds)
        )
        await self._db.commit()
        if row is None:
            return "not_stale"
        try:
            post = await self._attempts.get_by_id(row.post_id)
            if post is None:
                return await self._finish(row, S.FAILED, reason="SCHEDULE_INTEGRITY", message=_msg("SCHEDULE_INTEGRITY"))
            state = post.workflow_status
            if state == W.PUBLISHED.value:
                return await self._finish_from_published_recovery(row, post)
            if state in (W.PUBLISH_UNKNOWN.value, W.PUBLISH_FAILED.value):
                return await self._map_post_outcome(row, post)
            if state != W.APPROVED.value:
                return await self._finish(row, S.FAILED, reason="POST_NOT_APPROVED", message=_msg("POST_NOT_APPROVED"))
            if post.google_post_resource_id or post.google_create_started_at is not None:
                location = await self._locations.get_by_id(post.gmb_location_id, now=utcnow())
                account = await self._accounts.get_by_id(location.gmb_account_id) if location else None
                if account is None:
                    return await self._finish(row, S.FAILED, reason="ACCOUNT_DISCONNECTED", message=_msg("ACCOUNT_DISCONNECTED"))
                return await self._publish_and_map(row, post, account.user_id)
            return await self._requeue_or_fail(row, post, fail_reason="CLAIM_ABANDONED")
        except Exception:  # noqa: BLE001
            logger.exception("gmb_post_schedule.recovery_crashed", extra={"schedule_id": str(schedule_id)})
            try:
                await self._db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return "left_for_recovery"

    async def _finish_from_published_recovery(self, row: GmbPostSchedule, post: GmbPostGenerationAttempt) -> str:
        # A stale claim whose post is PUBLISHED: nothing else can publish a post
        # while its schedule is PUBLISHING (publish-now and edit are refused), so
        # the worker died after Google succeeded but before recording it here.
        return await self._finish(row, S.PUBLISHED, published_at=post.published_at or utcnow())
