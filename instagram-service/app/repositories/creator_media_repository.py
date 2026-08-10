"""Persistence for `CreatorMedia`. No Graph API calls — that's
`MediaSyncService`'s concern; this layer only persists whatever it's given.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.creator_media import CreatorMedia
from app.models.enums import Platform


class CreatorMediaRepository:
    """CRUD access to the `instagram.creator_media` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_by_platform_media_id(
        self,
        *,
        creator_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        platform_media_id: str,
        platform: Platform = Platform.INSTAGRAM,
        caption: str | None = None,
        media_type: str | None = None,
        media_product_type: str | None = None,
        media_url: str | None = None,
        thumbnail_url: str | None = None,
        permalink: str | None = None,
        posted_at: datetime | None = None,
        like_count: int | None = None,
        comments_count: int | None = None,
        payload: dict | None = None,
    ) -> CreatorMedia:
        """Create or refresh the row for `(platform, platform_media_id)` —
        idempotent sync, same shape as `InstagramAccountRepository.
        upsert_by_instagram_user_id`. This is what makes repeated sync
        calls safe to avoid duplicates: a media item already stored just
        gets its projected fields (like_count, comments_count, ...)
        refreshed in place.
        """
        media = await self.get_by_platform_media_id(platform_media_id, platform=platform)
        if media is None:
            media = CreatorMedia(
                platform=platform,
                platform_media_id=platform_media_id,
                creator_id=creator_id,
                instagram_account_id=instagram_account_id,
            )
            self._session.add(media)

        media.creator_id = creator_id
        media.instagram_account_id = instagram_account_id
        media.caption = caption
        media.media_type = media_type
        media.media_product_type = media_product_type
        media.media_url = media_url
        media.thumbnail_url = thumbnail_url
        media.permalink = permalink
        media.posted_at = posted_at
        media.like_count = like_count
        media.comments_count = comments_count
        media.payload = payload or {}

        await self._session.flush()
        return media

    async def get_by_platform_media_id(
        self, platform_media_id: str, *, platform: Platform = Platform.INSTAGRAM
    ) -> CreatorMedia | None:
        stmt = select(CreatorMedia).where(
            CreatorMedia.platform == platform, CreatorMedia.platform_media_id == platform_media_id
        )
        return await self._session.scalar(stmt)

    async def get_by_id(self, media_id: uuid.UUID) -> CreatorMedia | None:
        return await self._session.get(CreatorMedia, media_id)

    async def existing_platform_media_ids(
        self, platform_media_ids: list[str], *, platform: Platform = Platform.INSTAGRAM
    ) -> set[str]:
        """Used by `MediaSyncService` to detect where a sync page's newest
        item is already-known — see that module's docstring for the
        stop-early incremental-sync optimization this enables.
        """
        if not platform_media_ids:
            return set()
        stmt = select(CreatorMedia.platform_media_id).where(
            CreatorMedia.platform == platform,
            CreatorMedia.platform_media_id.in_(platform_media_ids),
        )
        return set(await self._session.scalars(stmt))

    async def list_for_account(
        self, instagram_account_id: uuid.UUID, *, limit: int = 25, offset: int = 0
    ) -> list[CreatorMedia]:
        """Newest-first, from local storage — no live Graph call per page view."""
        stmt = (
            select(CreatorMedia)
            .where(CreatorMedia.instagram_account_id == instagram_account_id)
            .order_by(CreatorMedia.posted_at.desc().nulls_last())
            .limit(limit)
            .offset(offset)
        )
        return list(await self._session.scalars(stmt))

    async def count_for_account(self, instagram_account_id: uuid.UUID) -> int:
        stmt = select(func.count()).select_from(CreatorMedia).where(
            CreatorMedia.instagram_account_id == instagram_account_id
        )
        return await self._session.scalar(stmt) or 0

    async def get_by_media_url_refresh_due(self, cutoff: datetime, *, limit: int) -> list[CreatorMedia]:
        """What `media_url_refresh_worker.py` polls each pass — never
        refreshed (`NULL`, includes every pre-existing row from before this
        column existed) or refreshed before `cutoff`, oldest-first so a
        backlog drains in order rather than the same rows starving newer
        ones. Bounded by `limit` (the worker's own batch-size config) — one
        Graph call per row, so this directly controls Meta API cost per pass.
        """
        stmt = (
            select(CreatorMedia)
            .where(
                (CreatorMedia.media_url_refreshed_at.is_(None))
                | (CreatorMedia.media_url_refreshed_at <= cutoff)
            )
            .order_by(CreatorMedia.media_url_refreshed_at.asc().nulls_first())
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def save(self, media: CreatorMedia) -> None:
        """Flush pending in-place attribute changes on an already-tracked
        media row — used by `media_url_refresh_worker` after updating
        `media_url`/`thumbnail_url`/`media_url_refreshed_at` directly,
        mirroring `InstagramAccountRepository.save`.
        """
        await self._session.flush()

    async def get_latest_for_account(self, instagram_account_id: uuid.UUID) -> CreatorMedia | None:
        """The creator's most recently posted synced media — what a future
        `media_scope=LATEST_MEDIA` automation resolves against (Feature 3).
        """
        stmt = (
            select(CreatorMedia)
            .where(CreatorMedia.instagram_account_id == instagram_account_id)
            .order_by(CreatorMedia.posted_at.desc().nulls_last())
            .limit(1)
        )
        return await self._session.scalar(stmt)
