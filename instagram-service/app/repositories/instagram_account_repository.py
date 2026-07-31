"""Persistence for `InstagramAccount`. No Graph API calls, no OAuth flow logic —
those are service-layer concerns (see Milestone 4).
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instagram_account import InstagramAccount


class InstagramAccountRepository:
    """CRUD access to the `instagram.instagram_accounts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_by_instagram_user_id(
        self,
        *,
        user_id: uuid.UUID,
        instagram_user_id: str,
        access_token: str,
        token_expires_at: datetime | None = None,
        username: str | None = None,
        account_type: str | None = None,
        name: str | None = None,
        profile_picture_url: str | None = None,
        followers_count: int | None = None,
        media_count: int | None = None,
        biography: str | None = None,
        website: str | None = None,
        profile_refreshed_at: datetime | None = None,
    ) -> InstagramAccount:
        """Create or refresh the row for `instagram_user_id` (idempotent OAuth connect/reconnect)."""
        account = await self.get_by_instagram_user_id(instagram_user_id)
        if account is None:
            account = InstagramAccount(user_id=user_id, instagram_user_id=instagram_user_id)
            self._session.add(account)

        account.user_id = user_id
        account.access_token = access_token
        account.token_expires_at = token_expires_at
        account.username = username
        account.account_type = account_type
        account.name = name
        account.profile_picture_url = profile_picture_url
        account.followers_count = followers_count
        account.media_count = media_count
        account.biography = biography
        account.website = website
        account.profile_refreshed_at = profile_refreshed_at
        account.connected = True

        await self._session.flush()
        return account

    async def get_by_id(self, account_id: uuid.UUID) -> InstagramAccount | None:
        return await self._session.get(InstagramAccount, account_id)

    async def get_by_instagram_user_id(self, instagram_user_id: str) -> InstagramAccount | None:
        stmt = select(InstagramAccount).where(
            InstagramAccount.instagram_user_id == instagram_user_id
        )
        return await self._session.scalar(stmt)

    # --- LEGACY: Facebook Login for Business (commented out, not deleted) ---
    # async def get_by_facebook_page_id(self, facebook_page_id: str) -> InstagramAccount | None:
    #     """Used by webhook/automation flows to resolve an inbound Meta event to a Sendlo account."""
    #     stmt = select(InstagramAccount).where(
    #         InstagramAccount.facebook_page_id == facebook_page_id,
    #         InstagramAccount.connected.is_(True),
    #     )
    #     return await self._session.scalar(stmt)

    async def get_connected_by_instagram_user_id(self, instagram_user_id: str) -> InstagramAccount | None:
        """Used by webhook/automation flows to resolve an inbound Meta event
        to a Sendlo account — Meta's Instagram Login webhook payload carries
        this same id directly in `entry[].id` (see webhook-service's
        `payload_parser.py`), so no separate Page-id lookup exists anymore.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.instagram_user_id == instagram_user_id,
            InstagramAccount.connected.is_(True),
        )
        return await self._session.scalar(stmt)

    async def get_by_token_expiring_before(self, cutoff: datetime) -> list[InstagramAccount]:
        """Connected accounts whose long-lived token expires before
        `cutoff` — what `token_refresh_worker.py` polls to decide which
        accounts need a refresh call this pass.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.connected.is_(True),
            InstagramAccount.token_expires_at.is_not(None),
            InstagramAccount.token_expires_at <= cutoff,
        )
        return list(await self._session.scalars(stmt))

    async def get_by_profile_refresh_due(self, cutoff: datetime) -> list[InstagramAccount]:
        """Connected accounts whose profile data hasn't been refreshed since
        `cutoff` (or never) — what `profile_refresh_worker.py` polls each
        pass. Deliberately a separate query from `get_by_token_expiring_before`:
        token refresh is driven by Meta's 60-day expiry, profile refresh by
        a fixed cadence — conflating the two would mean profile data only
        updates on whatever schedule the token happens to need renewing.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.connected.is_(True),
            (InstagramAccount.profile_refreshed_at.is_(None))
            | (InstagramAccount.profile_refreshed_at <= cutoff),
        )
        return list(await self._session.scalars(stmt))

    async def list_for_user(self, user_id: uuid.UUID) -> list[InstagramAccount]:
        stmt = select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        return list(await self._session.scalars(stmt))

    async def get_connected_for_user(self, user_id: uuid.UUID) -> InstagramAccount | None:
        """Unlike `list_for_user` (returns both connected and disconnected
        rows), this is "the account satisfying Milestone 10's capability
        gate for this user," if any.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.user_id == user_id, InstagramAccount.connected.is_(True)
        )
        return await self._session.scalar(stmt)

    async def list_all(self) -> list[InstagramAccount]:
        """Used by `rebuild_instagram_status` (Milestone 10) to replay
        `InstagramStatusChangedEvent` for every account — not a request-path query.
        """
        stmt = select(InstagramAccount)
        return list(await self._session.scalars(stmt))

    async def disconnect(self, account: InstagramAccount) -> None:
        account.connected = False
        await self._session.flush()

    async def save(self, account: InstagramAccount) -> None:
        """Flush pending in-place attribute changes on an already-tracked
        account — used by `token_refresh_worker` after updating
        `access_token`/`token_expires_at`/`last_refreshed_at` directly.
        """
        await self._session.flush()
