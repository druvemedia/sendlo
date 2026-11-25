"""`/accounts/{id}/media*` and `/media/{id}` routes — Foundation Sprint,
Feature 2. All authenticated; ownership (a user can only see their own
accounts' media) is enforced inside `MediaSyncService`, matching the
convention every other route in this service already follows.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user_id, get_media_sync_service, get_unrestricted_user_id
from app.schemas.media import CreatorMediaResponse, MediaListResponse, MediaSyncResponse
from app.services.media_sync_service import MediaSyncService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("/accounts/{account_id}/media/sync")
async def sync_media(
    account_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),  # H1 / H-A: Meta call + new rows
    service: MediaSyncService = Depends(get_media_sync_service),
) -> dict:
    """Fetch and store new media from Meta for this account. Incremental —
    stops as soon as it reaches media already synced (see
    `MediaSyncService` for why), so a repeated call is cheap.
    """
    items = await service.sync_media(user_id=user_id, account_id=account_id)
    return success_response(
        message=f"Synced {len(items)} new media item(s)",
        data=MediaSyncResponse(
            synced_count=len(items),
            items=[CreatorMediaResponse.model_validate(m) for m in items],
        ).model_dump(mode="json"),
    )


@router.get("/accounts/{account_id}/media")
async def list_media(
    account_id: uuid.UUID,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: MediaSyncService = Depends(get_media_sync_service),
) -> dict:
    """List locally-synced media for this account — reads Sendlo's own
    storage, never calls Meta directly (see `POST .../media/sync` for that).
    """
    items, total = await service.list_media(
        user_id=user_id, account_id=account_id, limit=limit, offset=offset
    )
    return success_response(
        data=MediaListResponse(
            items=[CreatorMediaResponse.model_validate(m) for m in items], total=total
        ).model_dump(mode="json")
    )


@router.get("/media/{media_id}")
async def get_media(
    media_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: MediaSyncService = Depends(get_media_sync_service),
) -> dict:
    media = await service.get_media(user_id=user_id, media_id=media_id)
    return success_response(data=CreatorMediaResponse.model_validate(media).model_dump(mode="json"))
