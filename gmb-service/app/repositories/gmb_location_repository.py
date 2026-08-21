"""Persistence for `GmbLocation`."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation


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
    ) -> GmbLocation:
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

        location.display_name = display_name
        location.address = address
        # Never downgrade a previously-confirmed verification signal to
        # NULL just because this pass couldn't re-derive it — only apply
        # an actual new value.
        if is_verified is not None:
            location.is_verified = is_verified
        location.last_synced_at = synced_at

        await self._session.flush()
        return location

    async def get_by_id(self, location_id: uuid.UUID) -> GmbLocation | None:
        return await self._session.get(GmbLocation, location_id)

    async def get_owned_by_user(self, *, location_id: uuid.UUID, user_id: uuid.UUID) -> GmbLocation | None:
        """A location "owned by" `user_id` means it belongs to one of that
        user's connected `GmbAccount` rows — there is no `user_id` column
        directly on `GmbLocation` (see the model's docstring reasoning:
        ownership is anchored on the account, not denormalized further).
        """
        stmt = (
            select(GmbLocation)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(GmbLocation.id == location_id, GmbAccount.user_id == user_id)
        )
        return await self._session.scalar(stmt)

    async def list_for_account(self, gmb_account_id: uuid.UUID) -> list[GmbLocation]:
        stmt = select(GmbLocation).where(GmbLocation.gmb_account_id == gmb_account_id)
        return list(await self._session.scalars(stmt))

    async def set_enabled(self, location: GmbLocation, *, enabled: bool) -> None:
        location.enabled = enabled
        await self._session.flush()

    # ------------------------------------------------------------------
    # Review sync (Phase 2)
    # ------------------------------------------------------------------
    async def get_due_for_review_sync(self, *, now: datetime, limit: int) -> list[GmbLocation]:
        """Eligible = enabled + belongs to a still-connected account (see
        `review_sync_service.py`'s module docstring for why verification
        state is NOT part of this filter — reading reviews doesn't require
        a verified location, only replying to them does, which is a later
        phase's concern). Due = never synced (`next_review_sync_at IS
        NULL`) or the schedule has arrived.
        """
        stmt = (
            select(GmbLocation)
            .join(GmbAccount, GmbAccount.id == GmbLocation.gmb_account_id)
            .where(
                GmbLocation.enabled.is_(True),
                GmbAccount.connected.is_(True),
                or_(
                    GmbLocation.next_review_sync_at.is_(None),
                    GmbLocation.next_review_sync_at <= now,
                ),
            )
            .order_by(GmbLocation.next_review_sync_at.asc().nulls_first())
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
        """
        location.next_review_sync_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def save(self, location: GmbLocation) -> None:
        await self._session.flush()
