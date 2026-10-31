"""GMB-PHOTOS-1: request/response schemas for business photos.

Responses never carry the private object key, the Google media resource name, any
Google URL or OAuth detail — only owner-facing state and what the owner may do next
(`can_retry`, `can_delete_from_google`, ...). The photo bytes are served only by the
owner-only preview route.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, computed_field

from app.models.enums import GmbLocationPhotoStatus as S


class LocationPhotoResponse(BaseModel):
    model_config = {"from_attributes": True}

    id: UUID
    location_id: UUID
    batch_id: UUID | None
    batch_index: int | None
    category: str
    status: str
    filename: str | None
    width: int
    height: int
    size_bytes: int
    created_at: datetime
    published_at: datetime | None
    removed_at: datetime | None
    removal_source: str | None
    failure_reason: str | None
    failure_message: str | None
    failure_retryable: bool | None
    attempt_count: int
    next_attempt_at: datetime | None
    # Internal-only inputs to the computed flags below; never serialized.
    has_google_id: bool
    has_local_copy: bool

    @classmethod
    def of(cls, photo) -> "LocationPhotoResponse":
        return cls(
            id=photo.id, location_id=photo.gmb_location_id, batch_id=photo.batch_id, batch_index=photo.batch_index,
            category=photo.category, status=photo.status, filename=photo.original_filename,
            width=photo.width, height=photo.height, size_bytes=photo.size_bytes, created_at=photo.created_at,
            published_at=photo.published_at, removed_at=photo.removed_at, removal_source=photo.removal_source,
            failure_reason=photo.failure_reason, failure_message=photo.failure_message,
            failure_retryable=photo.failure_retryable, attempt_count=photo.attempt_count,
            next_attempt_at=photo.next_attempt_at, has_google_id=bool(photo.google_media_name),
            has_local_copy=bool(photo.object_key),
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_retry(self) -> bool:
        """FAILED+retryable, or UNKNOWN (the retry then needs `accept_duplicate_risk`)."""
        retryable = (self.status == S.FAILED.value and bool(self.failure_retryable)) or self.status == S.UNKNOWN.value
        return retryable and self.has_local_copy

    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_delete_from_google(self) -> bool:
        return self.status == S.PUBLISHED.value and self.has_google_id

    @computed_field  # type: ignore[prop-decorator]
    @property
    def may_be_on_google(self) -> bool:
        """A local delete of such a photo needs `keep_on_google=true` (it stays live)."""
        return self.status in (S.PUBLISHED.value, S.UNKNOWN.value)

    def public(self) -> dict:
        return self.model_dump(mode="json", exclude={"has_google_id"})


class LocationPhotoRetryRequest(BaseModel):
    model_config = {"extra": "forbid"}

    # Required for an UNKNOWN photo: Google may already have it, and media.create has
    # no idempotency key, so retrying can publish a duplicate.
    accept_duplicate_risk: bool = False


class LocationPhotoGoogleDeleteRequest(BaseModel):
    model_config = {"extra": "forbid"}

    confirm: bool = False


def batch_payload(batch, photos: list, *, replayed: bool = False) -> dict:
    """The batch as originally answered (accepted indexes + per-file rejections) with
    every accepted photo's CURRENT state and a progress summary."""
    views = [LocationPhotoResponse.of(p) for p in photos]
    counts = {s.value.lower(): 0 for s in S}
    for v in views:
        counts[v.status.lower()] += 1
    open_count = counts["queued"] + counts["uploading"]
    return {
        "batch_id": str(batch.id),
        "location_id": str(batch.gmb_location_id),
        "category": batch.category,
        "file_count": batch.file_count,
        "created_at": batch.created_at.isoformat() if batch.created_at else None,
        "replayed": replayed,
        "accepted": [v.public() for v in views],
        "rejected": list(batch.rejected or []),
        "progress": {**counts, "accepted": len(views), "rejected": len(batch.rejected or []), "done": open_count == 0},
    }
