"""Persistence for `GmbLocation`."""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation_settings import GmbAutomationSettings
from app.models.enums import GmbProfileSyncStatus, GmbReplyMode, ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.reply_automation_consent import GmbReplyAutomationConsent


class GmbLocationRepository:
    """CRUD access to the `gmb.gmb_locations` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self,
        *,
        gmb_account_id: uuid.UUID,
        google_account_resource: str,
        google_location_resource: str,
        display_name: str | None,
        address: str | None,
        is_verified: bool | None,
        synced_at: datetime,
        content_expires_at: datetime | None,
    ) -> GmbLocation:
        """`content_expires_at` (GMB-2 compliance fix): discovery writes
        Business Profile API Content too (`display_name`/`address`/
        `is_verified`, plus the resource identifiers themselves). One shared
        `google_content_expires_at` governs every Content column on this row;
        GMB-RETENTION-1: it runs from the EARLIEST fetch of the Content the row
        still holds, so a discovery pass never extends older profile-only
        Content (`content_expires_at` is `synced_at + retention`; only the
        retention length is taken from it).
        """
        stmt = select(GmbLocation).where(
            GmbLocation.gmb_account_id == gmb_account_id,
            GmbLocation.google_location_resource == google_location_resource,
        )
        location = await self._session.scalar(stmt)
        if location is None:
            location = GmbLocation(
                gmb_account_id=gmb_account_id,
                google_account_resource=google_account_resource,
                google_location_resource=google_location_resource,
            )
            self._session.add(location)

        location.google_account_resource = google_account_resource
        location.google_location_resource = google_location_resource
        location.display_name = display_name
        location.address = address
        # Never downgrade a previously-confirmed verification signal to
        # NULL just because this pass couldn't re-derive it — only apply
        # an actual new value.
        if is_verified is not None:
            location.is_verified = is_verified
        # GMB-RETENTION-1: discovery re-fetches only the discovery group. Profile-only
        # Content keeps its own (older) fetch time and must never be extended by it:
        # already past retention -> cleared now and re-synced; otherwise the shared
        # clock runs from the EARLIER of the two fetches.
        retention = content_expires_at - synced_at if content_expires_at is not None else None
        profile_fetched_at = None
        if retention is not None and self._holds_profile_only_content(location):
            if location.last_profile_synced_at + retention <= synced_at:
                for field in self._PROFILE_ONLY_FIELDS:
                    setattr(location, field, None)
                location.profile_sync_status = GmbProfileSyncStatus.PENDING
            else:
                profile_fetched_at = location.last_profile_synced_at
        location.last_synced_at = synced_at
        location.google_content_expires_at = (
            None if retention is None else min(synced_at, profile_fetched_at or synced_at) + retention
        )
        # A fresh, successful discovery pass just proved this row's
        # Content is current again — it can no longer be "EXPIRED"
        # (whether or not a full profile sync has ever run for it).
        if location.profile_sync_status == GmbProfileSyncStatus.EXPIRED:
            location.profile_sync_status = GmbProfileSyncStatus.PENDING

        await self._session.flush()
        return location

    async def get_by_id(self, location_id: uuid.UUID, *, now: datetime | None = None) -> GmbLocation | None:
        location = await self._session.get(GmbLocation, location_id)
        if location is not None and now is not None:
            await self._apply_content_expiry(location, now=now)
        return location

    async def get_owned_by_user(
        self, *, location_id: uuid.UUID, user_id: uuid.UUID, now: datetime | None = None
    ) -> GmbLocation | None:
        """A location "owned by" `user_id` means it belongs to one of that
        user's connected `GmbAccount` rows — there is no `user_id` column
        directly on `GmbLocation` (see the model's docstring reasoning:
        ownership is anchored on the account, not denormalized further).

        `now` (GMB-2 compliance fix): when given, applies the same
        opportunistic expiry-clearing every read path applies — a caller
        must never see expired Business Profile API Content presented as
        current (see `_apply_content_expiry`).
        """
        stmt = (
            select(GmbLocation)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbLocation.id == location_id, GmbAccount.user_id == user_id)
        )
        location = await self._session.scalar(stmt)
        if location is not None and now is not None:
            await self._apply_content_expiry(location, now=now)
        return location

    async def list_for_account(self, gmb_account_id: uuid.UUID, *, now: datetime | None = None) -> list[GmbLocation]:
        stmt = select(GmbLocation).where(GmbLocation.gmb_account_id == gmb_account_id)
        locations = list(await self._session.scalars(stmt))
        if now is not None:
            for location in locations:
                await self._apply_content_expiry(location, now=now)
        return locations

    async def set_enabled(self, location: GmbLocation, *, enabled: bool) -> None:
        location.enabled = enabled
        await self._session.flush()

    # ------------------------------------------------------------------
    # Review sync (Phase 2)
    # ------------------------------------------------------------------
    async def get_due_for_review_sync(
        self, *, now: datetime, limit: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[GmbLocation]:
        """Eligible = enabled + belongs to a still-connected account (see
        `review_sync_service.py`'s module docstring for why verification
        state is NOT part of this filter — reading reviews doesn't require
        a verified location, only replying to them does, which is a later
        phase's concern). Due = never synced (`next_review_sync_at IS
        NULL`) or the schedule has arrived.

        GMB-2 compliance fix: also excludes any location whose
        `google_location_resource` is currently NULL (expired Business
        Profile API Content — see `GmbLocation`'s module docstring) —
        `review_sync_service.py`/`review_sync_worker.py` are NOT modified
        by this phase, but they'd build a broken Reviews API URL from a
        NULL resource, so this repository-level filter (not a change to
        either of those files) is the belt-and-suspenders defense
        alongside `_apply_content_expiry` already pushing
        `next_review_sync_at` far into the future on expiry.
        """
        stmt = (
            select(GmbLocation)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(
                GmbLocation.enabled.is_(True),
                GmbAccount.connected.is_(True),
                GmbLocation.google_location_resource.is_not(None),
                or_(
                    GmbLocation.next_review_sync_at.is_(None),
                    GmbLocation.next_review_sync_at <= now,
                ),
            )
            .order_by(GmbLocation.next_review_sync_at.asc().nulls_first())
            .limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(GmbLocation.id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def list_enabled_for_reply_automation(
        self, *, now: datetime, limit: int, exclude_user_ids: set[str] | None = None
    ) -> list[GmbLocation]:
        """GMB-9F: locations where automatic review-reply generation and
        publishing MAY be eligible right now — enabled, belongs to a
        still-connected account, has a resolvable
        `google_location_resource` (same three gates
        `get_due_for_review_sync` already applies, for the same reasons),
        PLUS the two automation-specific authorizations neither that query
        nor any other existing one needs: `gmb_automation_settings
        .reply_mode == 'AUTO_4_5'` AND an ACTIVE (unrevoked, already
        in-effect) `GmbReplyAutomationConsent` row — see
        `GmbReplyAutomationConsent.is_active` for the exact rule this
        mirrors via the join's own `revoked_at IS NULL` +
        `effective_from <= now` conditions.

        A cheap SCAN-TIME pre-filter, not the sole authority —
        `GmbReplyGenerationService.automate_review` re-verifies both
        `reply_mode` and consent again itself, against a fresh read,
        immediately before ever generating or publishing anything (see
        that method's own docstring)."""
        stmt = (
            select(GmbLocation)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .join(GmbAutomationSettings, GmbAutomationSettings.gmb_location_id == GmbLocation.id)
            .join(
                GmbReplyAutomationConsent,
                (GmbReplyAutomationConsent.gmb_location_id == GmbLocation.id)
                & GmbReplyAutomationConsent.revoked_at.is_(None)
                & (GmbReplyAutomationConsent.granted_by_user_id == GmbAccount.user_id),  # audit XS-01
            )
            .where(
                GmbLocation.enabled.is_(True),
                GmbAccount.connected.is_(True),
                GmbLocation.google_location_resource.is_not(None),
                GmbAutomationSettings.reply_mode == GmbReplyMode.AUTO_4_5.value,
                GmbReplyAutomationConsent.effective_from <= now,
            )
            # Sendlo V1.1 §5.7: restricted owners excluded IN the query.
            .where(GmbAccount.user_id.not_in([uuid.UUID(u) for u in exclude_user_ids]) if exclude_user_ids else True)
            .order_by(GmbLocation.id)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def save_review_sync_result(
        self,
        location: GmbLocation,
        *,
        status: ReviewSyncStatus,
        error: str | None,
        synced_at: datetime,
        next_sync_at: datetime,
    ) -> None:
        location.review_sync_status = status
        location.last_review_sync_error = error
        location.last_review_sync_at = synced_at
        location.next_review_sync_at = next_sync_at
        await self._session.flush()

    async def mark_due_now(self, location: GmbLocation) -> None:
        """Backing implementation of `POST /gmb/locations/{id}/sync` — sets
        the location up to be picked up on the review-sync-worker's *next*
        poll pass rather than performing any Google call inline in the
        HTTP request. Reuses the exact same due-scheduling mechanism as
        the regular interval, so no separate "manual sync queue" exists.

        Retained UNCHANGED as its own method (GMB-HARDEN-I1 Phase 2): the
        eligible path `ReviewQueryService.request_sync` actually takes now
        is `mark_queued` below, which also sets `review_sync_status`. This
        method still exists for anything that only ever wants the
        scheduling half with no status implication.
        """
        location.next_review_sync_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def mark_queued(self, location: GmbLocation) -> None:
        """GMB-HARDEN-I1 Phase 2: the actual backing implementation of
        `POST /gmb/locations/{id}/sync` for an ELIGIBLE location (see
        `ReviewQueryService.request_sync`'s own eligibility gate — the
        caller is responsible for confirming the location is actually
        runnable by the worker before calling this; this method itself
        performs no eligibility check and unconditionally writes both
        fields).

        Same due-scheduling write as `mark_due_now`, plus atomically
        (one `flush`, both columns in the same UPDATE) setting
        `review_sync_status = PENDING` — the SAME field the worker's own
        terminal write (`ReviewSyncService.sync_location`) later
        overwrites with OK/PARTIAL/FAILED. This is the one and only
        change to `PENDING`'s contract meaning: it no longer means only
        "never synced" — it now ALSO means "a sync is currently queued or
        running for this location". No new enum value, no migration (see
        `ReviewSyncStatus`'s own docstring, unchanged).

        Deliberately NOT `save_review_sync_result`: that method's shape
        (`status`, `error`, `synced_at`, `next_sync_at`) is the WORKER's
        terminal write, made once a sync attempt has actually concluded —
        reusing it here would require passing meaningless placeholder
        values for `error`/`synced_at` for a request that has not run at
        all yet. A clearly separate, narrowly-named method is safer than
        overloading either existing one.
        """
        location.next_review_sync_at = datetime.now(timezone.utc)
        location.review_sync_status = ReviewSyncStatus.PENDING
        await self._session.flush()

    async def save(self, location: GmbLocation) -> None:
        await self._session.flush()

    # ------------------------------------------------------------------
    # Google profile sync (GMB-2)
    # ------------------------------------------------------------------
    async def save_profile_sync_success(
        self,
        location: GmbLocation,
        *,
        display_name: str | None,
        address: str | None,
        phone_number: str | None,
        website_uri: str | None,
        primary_category_name: str | None,
        regular_hours: dict | None,
        business_status: str | None,
        place_id: str | None,
        service_items: list | None,
        synced_at: datetime,
        content_expires_at: datetime,
    ) -> None:
        """Anti-regression guard: if a NEWER successful sync has already
        landed on this row (its `last_profile_synced_at` is already later
        than this attempt's own `synced_at` — possible if two syncs for
        the same location raced and this one was the slower of the two),
        skip writing this attempt's results — a slower request must never
        overwrite a newer one's data with older data (GMB-2 concurrency
        requirement: timestamps/status must not move backward).

        `content_expires_at` (compliance fix): `synced_at + retention_days`;
        GMB-RETENTION-1 caps the new expiry at the last discovery + retention
        while discovery-only Content is held — the caller computes it (this repository has no `Settings` dependency,
        matching `save_review_sync_result`'s existing convention of
        taking `next_sync_at` as a parameter rather than reading config
        itself). Never extended by a failed attempt — see
        `save_profile_sync_failure`.

        `service_items` (GMB-10B-1): the caller's already-normalized
        snapshot (see `location_service._parse_service_items`) — this
        method does no parsing of its own, same as every other field
        here. Listed in `_CONTENT_FIELDS` below, so it is cleared by the
        existing Content-retention sweep exactly like every other
        Google-Content-derived field.
        """
        if location.last_profile_synced_at is not None and synced_at < location.last_profile_synced_at:
            return
        location.display_name = display_name
        location.address = address
        location.phone_number = phone_number
        location.website_uri = website_uri
        location.primary_category_name = primary_category_name
        location.regular_hours = regular_hours
        location.business_status = business_status
        location.place_id = place_id
        location.service_items = service_items
        location.last_profile_synced_at = synced_at
        # GMB-RETENTION-1: `locations.get` does not re-fetch the discovery-only Content
        # (the account resource, `is_verified`), so the clock runs from the EARLIER of
        # this fetch and the last discovery while that Content is held.
        discovered_at = location.last_synced_at if location.google_account_resource is not None else None
        location.google_content_expires_at = (
            None if content_expires_at is None
            else min(synced_at, discovered_at or synced_at) + (content_expires_at - synced_at)
        )
        location.profile_sync_status = GmbProfileSyncStatus.OK
        location.profile_sync_error = None
        await self._session.flush()

    async def save_profile_sync_failure(self, location: GmbLocation, *, error: str, attempted_at: datetime) -> None:
        """Records that the most recent attempt failed — deliberately
        does NOT touch `last_profile_synced_at` or any profile field:
        stale-but-valid last-known-good data must survive a transient
        failure untouched (GMB-2 requirement). Same anti-regression guard
        as the success path: a slow failing request must not clobber a
        meanwhile-successful sync's OK status with a stale FAILED one.
        """
        if location.last_profile_synced_at is not None and attempted_at < location.last_profile_synced_at:
            return
        location.profile_sync_status = GmbProfileSyncStatus.FAILED
        location.profile_sync_error = error
        await self._session.flush()

    # ------------------------------------------------------------------
    # Google Business Profile API Content retention (GMB-2 compliance fix)
    # ------------------------------------------------------------------
    # Every column the locked policy decision treats as Content — see
    # `GmbLocation`'s module docstring. Kept as one explicit list (not
    # derived reflectively) so it's obvious at a glance exactly what gets
    # cleared, and so a future new Content column must be added here
    # deliberately, not silently retained forever by omission.
    #: Content only `locations.get` (profile sync) writes — discovery never re-fetches it.
    _PROFILE_ONLY_FIELDS: tuple[str, ...] = (
        "phone_number",
        "website_uri",
        "primary_category_name",
        "regular_hours",
        "business_status",
        "place_id",
        "service_items",
    )

    @classmethod
    def _holds_profile_only_content(cls, location: GmbLocation) -> bool:
        return (
            location.last_profile_synced_at is not None
            and location.profile_sync_status != GmbProfileSyncStatus.EXPIRED
            and any(getattr(location, f) is not None for f in cls._PROFILE_ONLY_FIELDS)
        )

    _CONTENT_FIELDS: tuple[str, ...] = (
        "display_name",
        "address",
        "is_verified",
        "phone_number",
        "website_uri",
        "primary_category_name",
        "regular_hours",
        "business_status",
        "place_id",
        "service_items",
        "google_account_resource",
        "google_location_resource",
        "google_review_total",
        "google_review_average",
        "google_review_totals_at",
    )

    async def _apply_content_expiry(self, location: GmbLocation, *, now: datetime) -> bool:
        """Idempotent: a no-op unless `google_content_expires_at` is set
        AND has passed. Clears every `_CONTENT_FIELDS` column to NULL
        (never partial — retaining even one Content field under a
        different name would still violate the policy, same reasoning
        `gmb_reviews`' retention already established), sets
        `profile_sync_status = EXPIRED`, and clears
        `google_content_expires_at` itself (so re-running this against an
        already-cleared row does nothing further — there's nothing left
        to expire).

        Also pushes `next_review_sync_at` far into the future — the
        GMB-2-side mitigation for a real Phase-2 compatibility gap: once
        `google_location_resource` is NULL, `review_sync_service.py`
        cannot safely call Google for this location (see the module
        docstring's "GMB-3 integration requirement" note). This only
        writes a DATA FIELD `review_sync_worker.py`'s existing, UNMODIFIED
        due-query already reads — no change to that worker's code.

        Returns `True` iff this call actually cleared something (for the
        retention worker's own logging/counting), `False` for a no-op
        call (nothing expired, or already cleared).
        """
        if location.google_content_expires_at is None or location.google_content_expires_at > now:
            return False

        for field in self._CONTENT_FIELDS:
            setattr(location, field, None)
        location.google_content_expires_at = None
        location.profile_sync_status = GmbProfileSyncStatus.EXPIRED
        # Far enough that no ordinary review-sync cadence would reach it
        # before a future rediscovery legitimately reschedules it sooner
        # (plain `timedelta`, not `.replace(year=...)`, to avoid a
        # Feb-29-on-a-non-leap-year `ValueError`).
        location.next_review_sync_at = now + timedelta(days=365)
        await self._session.flush()
        return True

    async def clear_expired_content(self, *, now: datetime, limit: int = 500) -> int:
        """Periodic sweep (see `app/workers/profile_retention_worker.py`)
        for rows nobody has happened to read (and therefore opportunistically
        cleared via `_apply_content_expiry`) since they expired — the
        actual, unconditional compliance guarantee that Content is never
        left *stored* past its retention window, independent of whether
        any caller ever looks at it again. `limit` bounds one pass the
        same way `GmbReviewRepository.delete_expired_reviews` does, so a
        large backlog doesn't become one giant transaction.
        """
        stmt = (
            select(GmbLocation)
            .where(
                GmbLocation.google_content_expires_at.is_not(None),
                GmbLocation.google_content_expires_at <= now,
            )
            .limit(limit)
        )
        expired = list(await self._session.scalars(stmt))
        cleared = 0
        for location in expired:
            if await self._apply_content_expiry(location, now=now):
                cleared += 1
        return cleared

    async def clear_expired_review_totals(self, *, read_before: datetime) -> int:
        """Task 16: the review totals have their own read time. Discovery can keep a location's other Content fresh
        while its reviews are no longer synced (a disabled location), and must not keep these with it."""
        result = await self._session.execute(
            update(GmbLocation)
            .where(GmbLocation.google_review_totals_at <= read_before)
            .values(google_review_total=None, google_review_average=None, google_review_totals_at=None)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0
