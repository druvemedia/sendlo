"""GMB-PHOTOS-1: owner business photos for a location, published to its Google media.

All routes are owner-scoped (`user_id` -> account -> location; an unknown or foreign
location/photo is a 404) and nested under the location. Uploading is asynchronous:
`POST .../photos` validates and stores every file and answers 202 with per-file results;
`gmb-location-photo-worker` uploads accepted photos to Google. Progress is read with
`GET .../photo-batches/{id}` or the photo list. See `app/services/location_photo_service.py`.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from pydantic import WithJsonSchema

from app.api.deps import get_current_user_id, get_location_photo_service, get_unrestricted_user_id
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.location_photo import (
    LocationPhotoGoogleDeleteRequest,
    LocationPhotoResponse,
    LocationPhotoRetryRequest,
    batch_payload,
)
from app.services.location_photo_service import GmbLocationPhotoService
from app.services.series_idempotency import validate_key
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter()
settings = get_settings()

# Each its own scope, so a burst of one never exhausts another. Uploads decode images
# (the expensive part); deleting from Google and sync call Google. Every limit is counted
# per client IP address (`build_rate_limit_dependency` keys on `request.client.host`), NOT
# per authenticated user.
photo_upload_rate_limit = build_rate_limit_dependency(
    redis_client, limit=settings.gmb_location_photo_upload_rate_limit_per_hour, window_seconds=3600,
    scope="gmb-photo-upload",
)
photo_retry_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-photo-retry"
)
photo_delete_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="gmb-photo-delete"
)
photo_google_delete_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="gmb-photo-google-delete"
)
photo_sync_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="gmb-photo-sync"
)


# FastAPI describes an UploadFile as `contentMediaType: application/octet-stream`, which
# Swagger UI shows as a text box inside an array; `format: binary` gives it a file picker.
# Docs only — validation is unchanged.
PhotoFile = Annotated[UploadFile, WithJsonSchema({"type": "string", "format": "binary"})]


def _photo(row) -> dict:
    return LocationPhotoResponse.of(row).public()


@router.post(
    "/gmb/locations/{location_id}/photos",
    status_code=202,
    dependencies=[Depends(photo_upload_rate_limit)],
)
async def upload_photos(
    location_id: uuid.UUID,
    response: Response,
    files: list[PhotoFile] = File(...),
    category: str = Form(default="ADDITIONAL"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """`multipart/form-data`: one or more `files` parts plus an optional `category`
    (Google location-media category; default ADDITIONAL). Each file is validated,
    re-encoded (metadata stripped) and stored privately; the answer lists accepted
    photos (QUEUED for upload to Google) and rejected files with a reason. Optional
    `Idempotency-Key`: resending the same files with the same key replays the original
    batch (`Idempotent-Replayed: true`); the same key with other files is a 409."""
    key = validate_key(idempotency_key)
    result = await service.upload_batch(
        user_id=user_id, location_id=location_id, category=category, files=files, idempotency_key=key
    )
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return success_response(
        message="Photos received",
        data=batch_payload(result.batch, result.photos, replayed=result.replayed),
    )


@router.get("/gmb/locations/{location_id}/photo-batches/{batch_id}")
async def get_photo_batch(
    location_id: uuid.UUID,
    batch_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    result = await service.get_batch(user_id=user_id, location_id=location_id, batch_id=batch_id)
    return success_response(data=batch_payload(result.batch, result.photos))


@router.get("/gmb/locations/{location_id}/photos")
async def list_photos(
    location_id: uuid.UUID,
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """Photos uploaded through Sendlo (newest first), optionally filtered by status."""
    rows, total = await service.list_photos(
        user_id=user_id, location_id=location_id, status=status, page=page, page_size=page_size
    )
    return success_response(
        data=[_photo(r) for r in rows],
        metadata=ResponseMetadata(page=page, page_size=page_size, total=total),
    )


@router.get("/gmb/locations/{location_id}/photos/{photo_id}/image")
async def get_photo_image(
    location_id: uuid.UUID,
    photo_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> Response:
    """Owner-only preview of Sendlo's private copy: raw `image/jpeg`, never a URL or
    storage key, never cacheable by a shared cache. 404 once the copy is gone."""
    data = await service.preview(user_id=user_id, location_id=location_id, photo_id=photo_id)
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post(
    "/gmb/locations/{location_id}/photos/{photo_id}/retry",
    dependencies=[Depends(photo_retry_rate_limit)],
)
async def retry_photo(
    location_id: uuid.UUID,
    photo_id: uuid.UUID,
    body: LocationPhotoRetryRequest | None = None,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """Re-queues a FAILED (retryable) photo. An UNKNOWN photo — Google may already have
    it — needs `{"accept_duplicate_risk": true}`."""
    row = await service.retry(
        user_id=user_id, location_id=location_id, photo_id=photo_id,
        accept_duplicate_risk=bool(body and body.accept_duplicate_risk),
    )
    return success_response(message="Photo queued for upload", data=_photo(row))


@router.delete(
    "/gmb/locations/{location_id}/photos/{photo_id}",
    dependencies=[Depends(photo_delete_rate_limit)],
)
async def delete_photo(
    location_id: uuid.UUID,
    photo_id: uuid.UUID,
    keep_on_google: bool = Query(default=False),
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """Deletes Sendlo's record and private copy only — never the Google photo. A photo
    that is (or may be) on Google is refused unless `keep_on_google=true`."""
    copy_deleted = await service.delete_local(
        user_id=user_id, location_id=location_id, photo_id=photo_id, keep_on_google=keep_on_google
    )
    # `private_copy_deleted: false` = the record is gone but the stored file could not be
    # confirmed deleted (logged as an orphan for operators; nothing for the owner to do).
    return success_response(message="Photo deleted from Sendlo", data={"private_copy_deleted": copy_deleted})


@router.delete(
    "/gmb/locations/{location_id}/photos/{photo_id}/google",
    dependencies=[Depends(photo_google_delete_rate_limit)],
)
async def delete_photo_from_google(
    location_id: uuid.UUID,
    photo_id: uuid.UUID,
    body: LocationPhotoGoogleDeleteRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """Deletes the PUBLISHED photo from Google (`{"confirm": true}` required) and marks
    it REMOVED; Google reporting it already gone counts as deleted, and repeating it
    is a no-op. Sendlo's record and private copy are kept."""
    row = await service.delete_from_google(
        user_id=user_id, location_id=location_id, photo_id=photo_id, confirm=body.confirm
    )
    return success_response(message="Photo removed from Google", data=_photo(row))


@router.post(
    "/gmb/locations/{location_id}/photos/sync",
    dependencies=[Depends(photo_sync_rate_limit)],
)
async def sync_photos(
    location_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: GmbLocationPhotoService = Depends(get_location_photo_service),
) -> dict:
    """Read-only check against Google: a Sendlo-published photo is marked REMOVED only
    after Google's `media.get` returns 404 for it (photos published in the last 10 minutes
    are not judged). Any inconclusive Google answer aborts with nothing changed. Never
    uploads or deletes anything."""
    result = await service.sync(user_id=user_id, location_id=location_id)
    return success_response(
        message="Photos checked against Google",
        data={
            "checked": result.checked,
            "still_on_google": result.still_on_google,
            "removed": result.removed,
            "not_checked": result.not_checked,
            "google_media_total": result.google_media_total,
        },
    )
