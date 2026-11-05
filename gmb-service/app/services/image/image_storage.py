"""GMB-10D: object storage for generated post thumbnails and (GMB-10D.2) owner
logos, via the existing shared `MinioObjectStorage` wrapper (no raw MinIO SDK
calls here).

Two buckets, two privacy models:
  * THUMBNAILS (`MINIO_GMB_POST_IMAGES_BUCKET`) — deliberately public-read
    (the wrapper's bucket-scoped anonymous `GetObject` policy) so a future
    Google publication step (GMB-10E) can fetch the final image by URL. Keys
    are OPAQUE: `thumbnails/<hmac>.jpg`, where the hmac is derived from the
    attempt id with a domain-separated key. The attempt id never appears in a
    public URL, keys are unguessable, and they are deterministic per attempt —
    a retry (or a crash between upload and the DB update) overwrites the same
    object rather than leaking a new one.
  * OWNER LOGOS (`MINIO_GMB_LOGOS_BUCKET`) — PRIVATE: no anonymous policy (the
    shared wrapper actively strips any) and no public URL. They are read only
    server-side, to composite onto a thumbnail; the raw logo is never served.
    Logo keys are `{location_id}/{uuid}.png` (location-scoped, immutable,
    never derived from a user-supplied filename) and every logo
    read/write/delete is confined to exactly that shape, so a key can neither
    escape its prefix nor address a thumbnail.
Storage credentials stay in this service's settings and are never returned or
logged.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from typing import Protocol

from app.core.config import Settings
from sendlo_shared.storage import MinioObjectStorage, ObjectInfo

THUMBNAIL_PREFIX = "thumbnails/"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
#: The ONLY shape a logo object key may have: `{location uuid}/{uuid}.png`.
LOGO_KEY_RE = re.compile(rf"^{_UUID}/{_UUID}\.png$")
#: GMB-12G-2: the derived composite-ready logo of an original:
#: `{location uuid}/{uuid}.cutout.png` (same private bucket, same uuid).
LOGO_CUTOUT_KEY_RE = re.compile(rf"^{_UUID}/{_UUID}\.cutout\.png$")


def is_valid_logo_key(key: str | None) -> bool:
    return bool(key) and LOGO_KEY_RE.fullmatch(key) is not None


def is_valid_logo_cutout_key(key: str | None) -> bool:
    return bool(key) and LOGO_CUTOUT_KEY_RE.fullmatch(key) is not None


def _is_private_logo_key(key: str | None) -> bool:
    return is_valid_logo_key(key) or is_valid_logo_cutout_key(key)


def logo_cutout_key_for(original_key: str) -> str:
    """Deterministic per original: a repeated derivation of the same original
    can only ever overwrite its own cutout, never add a second one."""
    if not is_valid_logo_key(original_key):
        raise ValueError("logo key has an invalid shape")
    return original_key[: -len(".png")] + ".cutout.png"


class PostImageStore(Protocol):
    def key_for(self, attempt_id: uuid.UUID) -> str: ...
    def public_url(self, key: str) -> str: ...
    async def upload_thumbnail(self, *, key: str, data: bytes) -> None: ...
    async def stat_thumbnail(self, *, key: str) -> ObjectInfo | None: ...
    def logo_key_for(self, location_id: uuid.UUID) -> str: ...
    async def upload_logo(self, *, key: str, data: bytes) -> None: ...
    async def download_logo(self, *, key: str, max_bytes: int) -> bytes | None: ...
    async def delete_logo(self, *, key: str) -> None: ...
    async def delete(self, *, key: str) -> None: ...


class MinioPostImageStore:
    def __init__(
        self,
        settings: Settings,
        *,
        storage: MinioObjectStorage | None = None,
        logo_storage: MinioObjectStorage | None = None,
    ) -> None:
        self._secret = settings.jwt_secret_key.encode("utf-8")
        self._storage = storage or MinioObjectStorage(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
            bucket=settings.minio_gmb_post_images_bucket,
            public_base_url=settings.gmb_post_image_public_base_url,
        )
        # PRIVATE: `public_read=False`, no public_base_url (see module docstring).
        self._logo_storage = logo_storage or MinioObjectStorage(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
            bucket=settings.minio_gmb_logos_bucket,
            public_read=False,
        )
        self._public_base = settings.gmb_post_image_public_base_url.rstrip("/")

    # ---- thumbnails: PUBLIC bucket, opaque deterministic keys ---------------
    def key_for(self, attempt_id: uuid.UUID) -> str:
        digest = hmac.new(
            self._secret, b"gmb-post-thumbnail:" + str(attempt_id).encode(), hashlib.sha256
        ).hexdigest()[:40]
        return f"{THUMBNAIL_PREFIX}{digest}.jpg"

    def public_url(self, key: str) -> str:
        return f"{self._public_base}/{key}"

    async def upload_thumbnail(self, *, key: str, data: bytes) -> None:
        if not key.startswith(THUMBNAIL_PREFIX):
            raise ValueError("thumbnail key outside its prefix")
        await self._storage.upload(key=key, data=data, content_type="image/jpeg")

    async def stat_thumbnail(self, *, key: str) -> ObjectInfo | None:
        """GMB-10E: existence/size/content-type of a stored thumbnail without
        reading it (the publish pre-flight). Confined to the thumbnail prefix
        of the PUBLIC bucket — it can never look at a private logo."""
        if not key.startswith(THUMBNAIL_PREFIX):
            return None
        return await self._storage.stat(key=key)

    async def delete(self, *, key: str) -> None:
        if key.startswith(THUMBNAIL_PREFIX):
            await self._storage.delete(key=key)

    # ---- Sendlo V1.1.3 account deletion: STRICT deletes (raise on failure) --
    async def delete_thumbnails_strict(self, *, keys: list[str]) -> int:
        return await self._storage.delete_strict(keys=keys)

    async def delete_logos_for_location_strict(self, *, location_id: uuid.UUID) -> int:
        """Every private-bucket object under `{location_id}/` (logos and
        cutouts, current or orphaned)."""
        return await self._logo_storage.delete_prefix_strict(prefix=f"{location_id}/")

    # ---- owner logos: PRIVATE bucket, one fixed key shape -------------------
    def logo_key_for(self, location_id: uuid.UUID) -> str:
        return f"{location_id}/{uuid.uuid4()}.png"

    async def upload_logo(self, *, key: str, data: bytes) -> None:
        if not _is_private_logo_key(key):
            raise ValueError("logo key has an invalid shape")
        await self._logo_storage.store(key=key, data=data, content_type="image/png")

    async def download_logo(self, *, key: str, max_bytes: int) -> bytes | None:
        if not _is_private_logo_key(key):
            return None
        return await self._logo_storage.download(key=key, max_bytes=max_bytes)

    async def delete_logo(self, *, key: str) -> None:
        """Best-effort, like every storage delete. Confined to the logo shapes."""
        if _is_private_logo_key(key):
            await self._logo_storage.delete(key=key)
