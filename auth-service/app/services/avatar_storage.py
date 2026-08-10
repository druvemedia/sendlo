"""Thin MinIO wrapper for avatar objects — the only object-storage code in
this codebase (see `AvatarService` for why: no such capability existed
anywhere before Profile Management).

The official `minio` SDK is synchronous; every call here is offloaded via
`asyncio.to_thread`, the same pattern already used for `PyJWKClient`'s
blocking calls in `google_oauth_client.py`, rather than pulling in a
heavier async S3 client for a handful of simple operations.
"""

import asyncio
import io
import json

from minio import Minio
from minio.deleteobjects import DeleteObject

from app.core.config import Settings
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.avatar_storage")


def _bucket_read_only_policy(bucket: str) -> str:
    """Grants anonymous `GetObject` on objects inside `bucket` only —
    deliberately scoped to this one bucket's ARN, not the whole account, so
    a future second bucket (or any other MinIO data) is never made public
    as a side effect of this policy.
    """
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": ["*"]},
                    "Action": ["s3:GetObject"],
                    "Resource": [f"arn:aws:s3:::{bucket}/*"],
                }
            ],
        }
    )


class MinioAvatarStorage:
    def __init__(self, settings: Settings) -> None:
        self._bucket = settings.minio_avatars_bucket
        self._public_base_url = settings.avatar_public_base_url.rstrip("/")
        self._client = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
        )
        self._bucket_ready = False

    async def ensure_bucket(self) -> None:
        """Idempotent: creates the bucket + applies its scoped read-only
        policy on first use only, cached for the life of this process.
        """
        if self._bucket_ready:
            return
        await asyncio.to_thread(self._ensure_bucket_sync)
        self._bucket_ready = True

    def _ensure_bucket_sync(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)
            logger.info("avatar_storage.bucket_created", extra={"bucket": self._bucket})
        self._client.set_bucket_policy(self._bucket, _bucket_read_only_policy(self._bucket))

    async def upload(self, *, key: str, data: bytes, content_type: str) -> str:
        """Uploads and returns the public URL (via the Nginx `/avatars/`
        proxy — see `avatar_public_base_url`), never a raw MinIO/S3 URL.
        """
        await self.ensure_bucket()
        await asyncio.to_thread(self._upload_sync, key, data, content_type)
        return f"{self._public_base_url}/{key}"

    def _upload_sync(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            self._bucket, key, io.BytesIO(data), length=len(data), content_type=content_type
        )

    async def delete(self, *, key: str) -> None:
        """Best-effort: callers must never fail a request over cleanup —
        see `AvatarService`'s delete-after-commit callers.
        """
        try:
            await asyncio.to_thread(self._client.remove_object, self._bucket, key)
        except Exception:  # noqa: BLE001 - best-effort cleanup, never surfaced to the caller
            logger.warning("avatar_storage.delete_failed", extra={"key": key})

    async def delete_many(self, *, keys: list[str]) -> None:
        if not keys:
            return
        try:
            errors = await asyncio.to_thread(
                lambda: list(
                    self._client.remove_objects(self._bucket, [DeleteObject(k) for k in keys])
                )
            )
            for error in errors:
                logger.warning("avatar_storage.delete_failed", extra={"error": str(error)})
        except Exception:  # noqa: BLE001 - best-effort cleanup, never surfaced to the caller
            logger.warning("avatar_storage.delete_many_failed", extra={"keys": keys})

    def key_from_url(self, url: str | None) -> str | None:
        """Recovers the object key from a previously-stored public URL, so
        the old object can be deleted on replace. Returns `None` for
        anything not shaped like one of our own URLs (e.g. `None`, or a
        stale value predating this feature) — never raises.
        """
        if not url or not url.startswith(f"{self._public_base_url}/"):
            return None
        return url[len(self._public_base_url) + 1 :]
