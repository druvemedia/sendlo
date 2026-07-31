"""Syncs a connected account's own Instagram media into `creator_media`.

Incremental by design: Meta's `/me/media` returns newest-first, so once a
sync pass hits a `platform_media_id` already stored locally, everything
after it (this page and every subsequent page) is already synced too —
there's no need to keep paginating. A brand-new account with nothing
stored yet instead pages up to `max_pages` (default 2 x 25 = 50, matching
the "Latest 50" first-sync requirement).
"""

import uuid
from datetime import datetime

from app.models.creator_media import CreatorMedia
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import InstagramGraphClient
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("instagram-service.media_sync")


def _parse_media_timestamp(value: str | None) -> datetime | None:
    """Meta's `timestamp` field is ISO 8601 with a non-colon UTC offset
    (e.g. `2026-07-29T14:54:45+0000`, confirmed against a live response) —
    `datetime.fromisoformat` handles this natively on Python 3.11+.
    """
    if value is None:
        return None
    return datetime.fromisoformat(value)


class MediaSyncService:
    def __init__(
        self,
        *,
        account_repo: InstagramAccountRepository,
        media_repo: CreatorMediaRepository,
        graph_client: InstagramGraphClient,
    ) -> None:
        self._accounts = account_repo
        self._media = media_repo
        self._graph = graph_client

    async def sync_media(
        self, *, user_id: uuid.UUID, account_id: uuid.UUID, max_pages: int = 2, page_limit: int = 25
    ) -> list[CreatorMedia]:
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Instagram account not found")

        synced: list[CreatorMedia] = []
        after: str | None = None

        for _ in range(max_pages):
            response = await self._graph.get_media(
                access_token=account.access_token, after=after, limit=page_limit
            )
            items = response.get("data", [])
            if not items:
                break

            existing_ids = await self._media.existing_platform_media_ids(
                [item["id"] for item in items]
            )

            hit_known_media = False
            for item in items:
                if item["id"] in existing_ids:
                    hit_known_media = True
                    break
                media = await self._media.upsert_by_platform_media_id(
                    creator_id=user_id,
                    instagram_account_id=account_id,
                    platform_media_id=item["id"],
                    caption=item.get("caption"),
                    media_type=item.get("media_type"),
                    media_product_type=item.get("media_product_type"),
                    media_url=item.get("media_url"),
                    thumbnail_url=item.get("thumbnail_url"),
                    permalink=item.get("permalink"),
                    posted_at=_parse_media_timestamp(item.get("timestamp")),
                    like_count=item.get("like_count"),
                    comments_count=item.get("comments_count"),
                    payload=item,
                )
                synced.append(media)

            if hit_known_media:
                break

            after = response.get("paging", {}).get("cursors", {}).get("after")
            if after is None:
                break

        logger.info(
            "media_sync.completed",
            extra={"instagram_account_id": str(account_id), "synced_count": len(synced)},
        )
        return synced

    async def list_media(
        self, *, user_id: uuid.UUID, account_id: uuid.UUID, limit: int = 25, offset: int = 0
    ) -> tuple[list[CreatorMedia], int]:
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Instagram account not found")

        items = await self._media.list_for_account(account_id, limit=limit, offset=offset)
        total = await self._media.count_for_account(account_id)
        return items, total

    async def get_media(self, *, user_id: uuid.UUID, media_id: uuid.UUID) -> CreatorMedia:
        media = await self._media.get_by_id(media_id)
        if media is None or media.creator_id != user_id:
            raise NotFoundException("Media not found")
        return media
