"""GMB-PHOTOS-1: private object storage for owner-uploaded business photos.

Its OWN bucket (`MINIO_GMB_LOCATION_PHOTOS_BUCKET`), PRIVATE (`public_read=False`:
the shared wrapper actively removes any anonymous policy) and never proxied by Nginx
— Google receives the bytes through the media upload API, so no public URL exists.
Never the public thumbnail bucket (generated post images) and never the logo bucket.

Keys are `{location_id}/{photo_id}.jpg` — both server-generated UUIDs, never derived
from an uploaded filename — and every read/write/delete is confined to exactly that
shape, so a key can neither escape its location prefix nor address another bucket's
object. Keys are never returned by the API or logged (the shared wrapper does not log
private keys either).
"""

from __future__ import annotations

import asyncio
import re
import uuid

from app.core.config import Settings
from sendlo_shared.storage import MinioObjectStorage, StorageOperationError

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PHOTO_KEY_RE = re.compile(rf"^{_UUID}/{_UUID}\.jpg$")


def is_valid_photo_key(key: str | None) -> bool:
    return bool(key) and PHOTO_KEY_RE.fullmatch(key) is not None


class LocationPhotoStore:
    def __init__(
        self, settings: Settings, *, storage: MinioObjectStorage | None = None, verify_timeout_seconds: float = 10.0,
        download_timeout_seconds: float = 30.0,
    ) -> None:
        self._verify_timeout = verify_timeout_seconds
        self._download_timeout = download_timeout_seconds
        self._storage = storage or MinioObjectStorage(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
            bucket=settings.minio_gmb_location_photos_bucket,
            public_read=False,
        )

    async def delete_location_prefix_strict(self, *, location_id: uuid.UUID) -> int:
        """Sendlo V1.1.3 account deletion: every photo object under
        `{location_id}/`, strict (raises on failure)."""
        return await self._storage.delete_prefix_strict(prefix=f"{location_id}/")

    @staticmethod
    def key_for(location_id: uuid.UUID, photo_id: uuid.UUID) -> str:
        return f"{location_id}/{photo_id}.jpg"

    async def store(self, *, key: str, data: bytes) -> None:
        if not is_valid_photo_key(key):
            raise ValueError("photo key has an invalid shape")
        await self._storage.store(key=key, data=data, content_type="image/jpeg")

    async def download(self, *, key: str, max_bytes: int) -> bytes | None:
        """`None` for a missing/oversized/unreadable object or a key of another shape."""
        if not is_valid_photo_key(key):
            return None
        return await self._storage.download(key=key, max_bytes=max_bytes)

    async def download_strict(self, *, key: str, max_bytes: int) -> bytes | None:
        """For the worker (audit PH-01): `None` only when the store confirmed the object
        does not exist; `StorageOperationError` for anything that may pass (unreachable,
        no answer in time, refused); `StoredObjectTooLargeError` for a copy that can never
        be used. A key of another shape was never written by this class: `ValueError`."""
        if not is_valid_photo_key(key):
            raise ValueError("photo key has an invalid shape")
        try:
            return await asyncio.wait_for(
                self._storage.download_strict(key=key, max_bytes=max_bytes), timeout=self._download_timeout
            )
        except TimeoutError as exc:
            raise StorageOperationError("the photo store did not answer in time") from exc
        except StorageOperationError:
            raise
        except Exception as exc:  # noqa: BLE001 - any other failure of the store is not proof the photo is gone
            raise StorageOperationError("the photo store could not be read") from exc

    async def delete(self, *, key: str) -> bool:
        """Deletes the object and returns True ONLY when it is CONFIRMED absent afterwards.

        The shared wrapper's delete is best-effort (it swallows errors), so returning
        without an exception proves nothing: existence is re-checked with the tri-state
        `exists` and anything other than MinIO's authoritative "no such key" — still there,
        an error, or no answer within `verify_timeout_seconds` — is False, so the caller
        keeps its reference and retries later. Idempotent: an already-absent object is a
        confirmed delete. Never raises. Confined to the photo key shape (any other key is
        never touched and reported False)."""
        if not is_valid_photo_key(key):
            return False
        try:
            await self._storage.delete(key=key)
        except Exception:  # noqa: BLE001 - outcome decided by the existence check below
            pass
        try:
            present = await asyncio.wait_for(self._storage.exists(key=key), timeout=self._verify_timeout)
        except Exception:  # noqa: BLE001 - timeout / error => undetermined
            present = None
        return present is False
