"""Business logic for synchronizing Google Business Profile reviews into
Sendlo. One responsibility only, per the approved architecture: reliably
sync reviews and emit `gmb.review.discovered` when one is newly discovered
or changed. Never calls OpenAI, never generates or publishes a reply,
never touches usage — those are later phases.

New vs. updated review detection is a single mechanism: Google's
`updateTime` on the review differs from what's stored (or the review has
never been seen before). One event name, `gmb.review.discovered`,
represents both cases (`is_new` distinguishes them) — a separate
"gmb.review.updated" event would be routing infrastructure for a
distinction no consumer needs yet; see `GmbReviewDiscoveredEvent`'s
docstring in shared-lib.
"""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.enums import ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_review import GmbReview
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
    GoogleBusinessProfileClient,
    parse_review_media_items,
    parse_star_rating,
    sanitize_google_url,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.event_bus import EventPublisher, GmbReviewDiscoveredEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import capped_exponential_backoff_seconds

logger = get_logger("gmb-service.review_sync")


@dataclass
class ReviewSyncResult:
    pages_fetched: int
    new_count: int
    updated_count: int
    unchanged_count: int
    status: ReviewSyncStatus
    error: str | None


def _parse_rfc3339(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class ReviewSyncService:
    def __init__(
        self,
        *,
        settings: Settings,
        oauth_service: GmbOAuthService,
        google_client: GoogleBusinessProfileClient,
        account_repo: GmbAccountRepository,
        location_repo: GmbLocationRepository,
        review_repo: GmbReviewRepository,
        event_publisher: EventPublisher | None = None,
    ) -> None:
        self._settings = settings
        self._oauth = oauth_service
        self._google = google_client
        self._accounts = account_repo
        self._locations = location_repo
        self._reviews = review_repo
        self._events = event_publisher

    async def _publish(self, event) -> None:
        if self._events is not None:
            await self._events.publish(event)

    def _compute_next_sync_at(self, now: datetime) -> datetime:
        jitter = random.uniform(0, self._settings.gmb_review_sync_jitter_seconds)
        return now + timedelta(seconds=self._settings.gmb_review_sync_interval_seconds + jitter)

    async def _fetch_page_with_retry(
        self, *, access_token: str, location_resource: str, page_token: str | None
    ) -> dict:
        """Bounded retry for ONE page, transient failures only (429/5xx/
        timeout). 401/403/404 are never retried here — the caller decides
        what to do with each (see `_fetch_page`/`sync_location`).
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._google.list_reviews_page(
                    access_token=access_token,
                    location_resource=location_resource,
                    page_token=page_token,
                    page_size=self._settings.gmb_review_sync_page_size,
                )
            except GoogleRateLimitedError as exc:
                if attempt > self._settings.gmb_review_sync_max_retries:
                    raise
                delay = (
                    exc.retry_after_seconds
                    if exc.retry_after_seconds is not None
                    else capped_exponential_backoff_seconds(
                        attempt,
                        base_seconds=self._settings.gmb_review_sync_retry_base_seconds,
                        max_seconds=self._settings.gmb_review_sync_retry_max_seconds,
                    )
                )
                logger.warning(
                    "gmb_review_sync.rate_limited_retrying", extra={"attempt": attempt, "delay_seconds": delay}
                )
                await asyncio.sleep(delay)
            except (GoogleAuthExpiredError, GooglePermissionDeniedError, GoogleResourceNotFoundError):
                # Never retried by this loop — explicit re-raise for
                # readability even though it's the default behavior.
                raise
            except ExternalServiceException:
                if attempt > self._settings.gmb_review_sync_max_retries:
                    raise
                delay = capped_exponential_backoff_seconds(
                    attempt,
                    base_seconds=self._settings.gmb_review_sync_retry_base_seconds,
                    max_seconds=self._settings.gmb_review_sync_retry_max_seconds,
                )
                logger.warning(
                    "gmb_review_sync.transient_error_retrying", extra={"attempt": attempt, "delay_seconds": delay}
                )
                await asyncio.sleep(delay)

    async def _fetch_page(
        self, *, account: GmbAccount, location: GmbLocation, page_token: str | None
    ) -> dict:
        """One page, tolerating exactly one 401 by forcing a token
        refresh and retrying once. A second 401 (refreshed token still
        rejected) propagates — `sync_location` treats it as this pass's
        final failure, not an infinite loop.
        """
        access_token = await self._oauth.get_valid_access_token(account)
        try:
            return await self._fetch_page_with_retry(
                access_token=access_token,
                location_resource=location.google_location_resource,
                page_token=page_token,
            )
        except GoogleAuthExpiredError:
            logger.warning(
                "gmb_review_sync.token_rejected_forcing_refresh", extra={"gmb_account_id": str(account.id)}
            )

        # A dead grant (`invalid_grant`) is retired — account disconnected,
        # `gmb.status.changed` published after commit — inside
        # `GmbOAuthService._refresh` itself, for the forced refresh here AND
        # the proactive one above. Any other refresh failure (Google 5xx,
        # timeout, `invalid_client`) propagates WITHOUT disconnecting: it says
        # nothing about this account's grant.
        access_token = await self._oauth.force_refresh_access_token(account)

        return await self._fetch_page_with_retry(
            access_token=access_token,
            location_resource=location.google_location_resource,
            page_token=page_token,
        )

    async def _upsert_review(
        self, *, location: GmbLocation, raw: dict, now: datetime
    ) -> tuple[GmbReview, bool, bool]:
        reviewer = raw.get("reviewer") or {}
        reply = raw.get("reviewReply") or {}
        resource_name = raw.get("name", "")
        google_review_id = raw.get("reviewId") or resource_name.rsplit("/", 1)[-1]

        create_time = _parse_rfc3339(raw.get("createTime")) or now
        update_time = _parse_rfc3339(raw.get("updateTime")) or create_time
        reply_update_time = _parse_rfc3339(reply.get("updateTime"))
        retention_expires_at = now + timedelta(days=self._settings.gmb_review_content_retention_days)

        # GMB-9A: Google documents `profilePhotoUrl` as only populated for
        # non-anonymous reviewers; an anonymous reviewer's photo is dropped
        # here regardless, so it can never be stored or shown. Always
        # overwritten (like every other field) so a reviewer who becomes
        # anonymous loses a previously stored photo on the next sync.
        is_anonymous = reviewer.get("isAnonymous")
        profile_photo_url = None if is_anonymous is True else sanitize_google_url(reviewer.get("profilePhotoUrl"))

        return await self._reviews.upsert_from_google(
            gmb_location_id=location.id,
            google_review_id=google_review_id,
            google_review_resource=resource_name,
            reviewer_display_name=reviewer.get("displayName"),
            reviewer_profile_photo_url=profile_photo_url,
            reviewer_anonymous=is_anonymous,
            star_rating=parse_star_rating(raw.get("starRating")),
            comment=raw.get("comment"),
            google_create_time=create_time,
            google_update_time=update_time,
            google_reply_comment=reply.get("comment"),
            google_reply_update_time=reply_update_time,
            google_reply_state=reply.get("reviewReplyState"),
            google_policy_violation=reply.get("policyViolation"),
            google_review_reply_url=raw.get("reviewReplyUrl"),
            # GMB-9A: overwritten on every sync — `[]` when Google returns
            # none, so removed reviewer media disappears.
            review_media_items=parse_review_media_items(raw.get("reviewMediaItems")),
            last_synced_at=now,
            content_retention_expires_at=retention_expires_at,
        )

    @staticmethod
    def _store_totals(location: GmbLocation, page: dict, *, now: datetime) -> None:
        """Task 16: Google's own count and average, which every page carries. Its JSON leaves out a zero, so a page
        with neither reviews nor a count means there are none; reviews without a count means it is unknown."""
        total, average = page.get("totalReviewCount"), page.get("averageRating")
        if total is None and not page.get("reviews"):
            total = 0
        location.google_review_total = int(total) if total is not None else None
        location.google_review_average = float(average) if average is not None and total else None
        location.google_review_totals_at = now

    async def sync_location(self, *, location: GmbLocation, account: GmbAccount) -> ReviewSyncResult:
        """Full pagination walk for one location. Never raises — every
        failure mode is captured into the returned result and persisted
        onto `location` (`review_sync_status`/`last_review_sync_error`),
        so one location's failure can never abort the worker pass or take
        down other locations being processed the same cycle.
        """
        now = datetime.now(timezone.utc)
        pages_fetched = 0
        new_count = updated_count = unchanged_count = 0
        status = ReviewSyncStatus.OK
        error: str | None = None
        page_token: str | None = None
        # Unified Notifications Phase 1: a location that has never completed a sync is being
        # backfilled — every review found now already existed, so none of them is news to the owner.
        # Read before this pass sets `last_review_sync_at`.
        initial_sync = location.last_review_sync_at is None

        try:
            while True:
                page = await self._fetch_page(account=account, location=location, page_token=page_token)

                if pages_fetched == 0:
                    self._store_totals(location, page, now=now)
                for raw_review in page.get("reviews", []):
                    review, is_new, changed = await self._upsert_review(location=location, raw=raw_review, now=now)
                    if is_new:
                        new_count += 1
                    elif changed:
                        updated_count += 1
                    else:
                        unchanged_count += 1
                    if is_new or changed:
                        await self._publish(
                            GmbReviewDiscoveredEvent(
                                user_id=str(account.user_id),
                                gmb_account_id=str(account.id),
                                gmb_location_id=str(location.id),
                                gmb_review_id=str(review.id),
                                google_review_id=review.google_review_id,
                                google_review_resource=review.google_review_resource,
                                is_new=is_new,
                                initial_sync=initial_sync,
                                google_create_time=review.google_create_time,
                            )
                        )

                pages_fetched += 1
                page_token = page.get("nextPageToken")
                if not page_token or pages_fetched >= self._settings.gmb_review_sync_max_pages:
                    break
        except ExternalServiceException as exc:
            # Covers GoogleAuthExpiredError (second 401 after refresh),
            # GooglePermissionDeniedError, GoogleResourceNotFoundError, and
            # the generic 5xx/timeout case once retries are exhausted.
            # PARTIAL (not FAILED) if at least one page had already synced
            # successfully before this — per the approved architecture, a
            # location must never be reported as fully synchronized when
            # the walk stopped partway through.
            status = ReviewSyncStatus.PARTIAL if pages_fetched > 0 else ReviewSyncStatus.FAILED
            error = str(exc)[:1000]
            logger.error(
                "gmb_review_sync.location_failed",
                extra={
                    "gmb_location_id": str(location.id),
                    "pages_fetched": pages_fetched,
                    "status": status.value,
                    "error": error,
                },
            )
        except Exception:  # noqa: BLE001 - GMB-3: this method's own contract
            # (see its docstring) is "never raises" — an unclassified bug
            # (e.g. malformed Google data `_upsert_review`/`_parse_rfc3339`
            # didn't anticipate) must still land as a sanitized FAILED/
            # PARTIAL status on THIS location, not propagate and take down
            # the worker's whole batch (see `review_sync_worker.py`'s
            # `run_once`). The message is deliberately generic, never
            # `str(exc)` — an unclassified exception's text could echo back
            # a fragment of Google-provided review Content (e.g. a
            # malformed timestamp string), unlike the classified Google
            # exceptions above, whose messages are already sanitized (see
            # `google_client._safe_google_error_detail`). Full traceback
            # still reaches the logs via `logger.exception`.
            status = ReviewSyncStatus.PARTIAL if pages_fetched > 0 else ReviewSyncStatus.FAILED
            error = "Unexpected error during review sync"
            logger.exception(
                "gmb_review_sync.location_failed_unexpected",
                extra={"gmb_location_id": str(location.id), "pages_fetched": pages_fetched, "status": status.value},
            )

        location.review_sync_status = status
        location.last_review_sync_error = error
        # GMB-3 fix: only a sync that made real progress (OK or PARTIAL —
        # i.e. `status != FAILED`) updates `last_review_sync_at`. A total
        # FAILED attempt (nothing synced this pass) must not make stale
        # data look freshly synced — same "never update on failure"
        # contract this codebase already established for
        # `GmbLocation.last_profile_synced_at` (see that field's own
        # docstring). `next_review_sync_at` is still always rescheduled
        # below, success or failure, so a failed location is retried later
        # rather than becoming permanently "due" (an uncontrolled retry
        # loop) or permanently stuck.
        if status != ReviewSyncStatus.FAILED:
            location.last_review_sync_at = now
        location.next_review_sync_at = self._compute_next_sync_at(now)
        await self._locations.save(location)

        logger.info(
            "gmb_review_sync.location_completed",
            extra={
                "gmb_location_id": str(location.id),
                "status": status.value,
                "pages_fetched": pages_fetched,
                "new_reviews": new_count,
                "updated_reviews": updated_count,
                "unchanged_reviews": unchanged_count,
            },
        )
        return ReviewSyncResult(pages_fetched, new_count, updated_count, unchanged_count, status, error)
