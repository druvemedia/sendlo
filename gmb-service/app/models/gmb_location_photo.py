"""GMB-PHOTOS-1: owner-uploaded business photos for ONE location, published to the
location's Google media (`accounts.locations.media`).

    GmbLocationPhotoBatch   one upload request (owner, location, category, the per-file
      │                     rejections, an optional idempotency key)
      └─ GmbLocationPhoto   one ACCEPTED file: Sendlo's private, re-encoded copy plus its
                            Google publication state (see `GmbLocationPhotoStatus`)

Deliberately separate from generated post images (`GmbPostGenerationAttempt.image_*`,
the PUBLIC thumbnail bucket, the post-series image jobs): different owner, different
privacy model (a PRIVATE bucket, never served publicly), different Google API (location
media, uploaded from bytes — Local Posts can only take a public `sourceUrl`).

Content retention: `google_media_name` is Business Profile API Content, so it is kept
for at most `gmb_post_content_retention_days` (capped at 30) after creation and then
cleared by the worker's sweep — after that Sendlo can no longer address (delete/sync)
that Google photo, exactly like an expired Local Post id. Google's `googleUrl` /
`thumbnailUrl` are never stored. The private copy (`object_key`) is Sendlo's own data
and is deleted `gmb_location_photo_local_retention_days` after publication/removal.

Duplicates: `content_sha256` (of the UPLOADED bytes) is unique per location among ACTIVE
photos, so the same file can never be queued twice — not by a resend, a second tab, or a
race between two concurrent batches (the database is the final guarantee). A FAILED or
REMOVED photo is certainly not on Google, so it doesn't block uploading that file again
(audit PH-02); its row stays as history. UNKNOWN does block: Google may have the photo.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


#: Statuses the duplicate rule ignores. The unique index below spells them out: keep both (and its migration) equal.
INACTIVE_PHOTO_STATUSES = ("FAILED", "REMOVED")


class GmbLocationPhotoBatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One bulk upload request. `rejected` is the per-file rejection list returned by
    the original request (`[{index, filename, reason, message}]`, no file content), so
    a replay with the same `Idempotency-Key` returns the same answer. Accepted files
    are the photos pointing at this batch (their CURRENT state is what progress shows)."""

    __tablename__ = "gmb_location_photo_batches"
    # Server defaults (created_at/updated_at) come back with the INSERT, so a
    # freshly-created row can be serialized without a lazy load.
    __mapper_args__ = {"eager_defaults": True}

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    # auth-service user id — no cross-schema FK (same convention as every other gmb table).
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    file_count: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    rejected: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # SHA-256 of the `Idempotency-Key` (the key itself is never stored) and of the request
    # content (category + every file's digest, in order) — a reused key with different
    # content is refused instead of silently replaying the wrong batch.
    idempotency_key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index(
            "uq_gmb_location_photo_batches_idempotency", "created_by_user_id", "gmb_location_id",
            "idempotency_key_hash", unique=True, postgresql_where=text("idempotency_key_hash IS NOT NULL"),
        ),
        Index("ix_gmb_location_photo_batches_location", "gmb_location_id", "created_at"),
    )


class GmbLocationPhoto(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gmb_location_photos"
    # Server defaults (created_at/updated_at) come back with the INSERT, so a
    # freshly-created row can be serialized without a lazy load.
    __mapper_args__ = {"eager_defaults": True}

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id", ondelete="CASCADE"), nullable=False
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_location_photo_batches.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 0-based position of the file in its upload request (per-file results line up with it).
    batch_index: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    uploaded_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)

    # --- Sendlo's private copy (re-encoded, metadata-free JPEG) ---
    # `{location_id}/{photo_id}.jpg` in the PRIVATE photo bucket; never returned by the API.
    # NULL once the retention sweep (or a local delete) removed the object.
    object_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)

    # --- Google publication ---
    # `accounts/{a}/locations/{l}/media/{m}` — Business Profile API Content (see module docstring).
    google_media_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_content_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Committed immediately BEFORE `media.create` is sent; cleared once its outcome is
    # known. A claim that dies while this is set may have created the photo -> UNKNOWN.
    google_create_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # OWNER (deleted through Sendlo) | SYNC (found missing on Google).
    removal_source: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # --- worker bookkeeping ---
    failure_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    failure_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    failure_retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_gmb_location_photos_active_sha256", "gmb_location_id", "content_sha256", unique=True,
            postgresql_where=text("status NOT IN ('FAILED', 'REMOVED')"),
        ),
        Index("ix_gmb_location_photos_location_created", "gmb_location_id", "created_at"),
        Index("ix_gmb_location_photos_batch_id", "batch_id"),
        Index("ix_gmb_location_photos_status_next_attempt", "status", "next_attempt_at"),
        Index(
            "ix_gmb_location_photos_google_expiry", "google_content_expires_at",
            postgresql_where=text("google_content_expires_at IS NOT NULL"),
        ),
    )
