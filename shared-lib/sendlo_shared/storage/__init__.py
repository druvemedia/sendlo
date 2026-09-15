"""Thin, generic MinIO/S3 wrapper — extracted from auth-service's
`MinioAvatarStorage` (the platform's only object-storage code until now)
the first time a second service (review-service, for business-owned
branding images) needs the exact same plumbing: ensure a bucket exists,
apply a bucket-scoped public-read policy, upload/delete objects, and
recover an object key from a previously-issued public URL.

Deliberately NOT a generic "media platform" — no presigned URLs, no
metadata table, no multi-tenant bucket routing. Each caller owns its own
bucket name, its own public base URL (its own Nginx proxy location), and
its own object-key convention; this class only removes the duplicated
MinIO SDK plumbing. `auth-service`'s `MinioAvatarStorage` is left exactly
as it is — this module does not change its behavior, and nothing here is
imported by auth-service.
"""

import asyncio
import io
import json

from minio import Minio
from minio.deleteobjects import DeleteObject

from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_shared.storage")


def bucket_read_only_policy(bucket: str) -> str:
    """Grants anonymous `GetObject` on objects inside `bucket` only —
    scoped to this one bucket's ARN, not the whole account, so a sibling
    bucket (or any other MinIO data) is never made public as a side effect.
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


class MinioObjectStorage:
    """One bucket's worth of public-read object storage. Construct one
    instance per bucket — same shape as `MinioAvatarStorage`, generalized
    to take its bucket/public-base-URL/credentials as plain arguments
    instead of reading a specific service's `Settings` object.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        secure: bool,
        bucket: str,
        public_base_url: str,
    ) -> None:
        self._bucket = bucket
        self._public_base_url = public_base_url.rstrip("/")
        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)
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
            logger.info("storage.bucket_created", extra={"bucket": self._bucket})
        self._client.set_bucket_policy(self._bucket, bucket_read_only_policy(self._bucket))

    async def upload(self, *, key: str, data: bytes, content_type: str) -> str:
        """Uploads and returns the public URL (via this bucket's Nginx
        proxy location — see `public_base_url`), never a raw MinIO/S3 URL.
        """
        await self.ensure_bucket()
        await asyncio.to_thread(self._upload_sync, key, data, content_type)
        return f"{self._public_base_url}/{key}"

    def _upload_sync(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            self._bucket, key, io.BytesIO(data), length=len(data), content_type=content_type
        )

    async def delete(self, *, key: str) -> None:
        """Best-effort: callers must never fail a request over cleanup."""
        try:
            await asyncio.to_thread(self._client.remove_object, self._bucket, key)
        except Exception:  # noqa: BLE001 - best-effort cleanup, never surfaced to the caller
            logger.warning("storage.delete_failed", extra={"key": key})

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
                logger.warning("storage.delete_failed", extra={"error": str(error)})
        except Exception:  # noqa: BLE001 - best-effort cleanup, never surfaced to the caller
            logger.warning("storage.delete_many_failed", extra={"keys": keys})

    def key_from_url(self, url: str | None) -> str | None:
        """Recovers the object key from a previously-stored public URL, so
        the old object can be deleted on replace. Returns `None` for
        anything not shaped like one of our own URLs — never raises.
        """
        if not url or not url.startswith(f"{self._public_base_url}/"):
            return None
        return url[len(self._public_base_url) + 1 :]
