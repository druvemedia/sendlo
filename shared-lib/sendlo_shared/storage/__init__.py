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
from dataclasses import dataclass

from minio import Minio
from minio.deleteobjects import DeleteObject
from minio.error import S3Error

from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("sendlo_shared.storage")


class StorageOperationError(ExternalServiceException):
    """A strict storage operation (`list_keys` / `delete_strict` /
    `delete_prefix_strict` / `download_strict`) did not definitely succeed.
    Message carries the bucket only — never object keys' contents or
    credentials."""

    error_code = "STORAGE_ERROR"


class StoredObjectTooLargeError(StorageOperationError):
    """`download_strict`: the object exists but is larger than the caller accepts, so a retry can't help."""


# S3/MinIO error codes that authoritatively mean "the object is not there".
_ABSENT_CODES = frozenset({"NoSuchKey", "NoSuchObject", "NoSuchBucket"})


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


@dataclass(frozen=True)
class ObjectInfo:
    """What `MinioObjectStorage.stat` learns about one stored object."""

    size: int
    content_type: str | None


class MinioObjectStorage:
    """One bucket's worth of object storage. Construct one instance per
    bucket — same shape as `MinioAvatarStorage`, generalized to take its
    bucket/public-base-URL/credentials as plain arguments instead of reading
    a specific service's `Settings` object.

    `public_read=True` (the default — every pre-existing consumer, unchanged)
    applies the bucket-scoped anonymous `GetObject` policy and serves objects
    through `public_base_url`. `public_read=False` makes the bucket PRIVATE:
    no anonymous access, no public URL — objects are reachable only with this
    service's own credentials (`store`/`download`/`delete`). A private bucket
    must be constructed without a `public_base_url`; `upload()` (which returns
    a public URL) refuses to run on it.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        secure: bool,
        bucket: str,
        public_base_url: str | None = None,
        public_read: bool = True,
    ) -> None:
        if public_read and not public_base_url:
            raise ValueError("a public-read bucket needs a public_base_url")
        if not public_read and public_base_url:
            raise ValueError("a private bucket must not be given a public_base_url")
        self._bucket = bucket
        self._public_read = public_read
        self._public_base_url = (public_base_url or "").rstrip("/")
        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)
        self._bucket_ready = False

    @property
    def public_read(self) -> bool:
        return self._public_read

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
        if self._public_read:
            self._client.set_bucket_policy(self._bucket, bucket_read_only_policy(self._bucket))
        else:
            # Private: actively REMOVE any bucket policy rather than merely
            # not setting one, so a bucket that was ever made public (a
            # mistaken pre-provision, a copied config) is corrected — MinIO's
            # default with no policy is "no anonymous access".
            self._client.delete_bucket_policy(self._bucket)

    async def upload(self, *, key: str, data: bytes, content_type: str) -> str:
        """Uploads and returns the public URL (via this bucket's Nginx
        proxy location — see `public_base_url`), never a raw MinIO/S3 URL.
        Public-read buckets only: a private bucket has no public URL, so it
        refuses here (use `store()`).
        """
        if not self._public_read:
            raise RuntimeError("upload() returns a public URL; use store() for a private bucket")
        await self.ensure_bucket()
        await asyncio.to_thread(self._upload_sync, key, data, content_type)
        return f"{self._public_base_url}/{key}"

    async def stat(self, *, key: str) -> ObjectInfo | None:
        """Existence + size + stored content type of one object, without
        reading it. `None` if the object is absent or the lookup fails —
        never raises, so a caller deciding "is this object usable?" gets a
        plain answer and no storage internals."""
        try:
            info = await asyncio.to_thread(self._client.stat_object, self._bucket, key)
        except Exception:  # noqa: BLE001 - missing/unreadable => "not there"
            return None
        return ObjectInfo(size=int(info.size), content_type=getattr(info, "content_type", None))

    async def exists(self, *, key: str) -> bool | None:
        """Tri-state existence check, for callers that must CONFIRM a delete (unlike
        `stat`, which folds "absent" and "lookup failed" into one `None`): `True` when
        MinIO returned the object's metadata, `False` only on MinIO's authoritative
        "no such key/bucket" answer, `None` when it could not be determined (network,
        auth, any other error). Never raises; never logs a private bucket's key."""
        try:
            await asyncio.to_thread(self._client.stat_object, self._bucket, key)
            return True
        except S3Error as exc:
            if exc.code in _ABSENT_CODES:
                return False
            logger.warning("storage.exists_failed", extra={**self._log_context(key), "code": exc.code})
            return None
        except Exception:  # noqa: BLE001 - undetermined, never surfaced
            logger.warning("storage.exists_failed", extra=self._log_context(key))
            return None

    async def store(self, *, key: str, data: bytes, content_type: str) -> None:
        """Uploads without returning any URL — the write path for a PRIVATE
        bucket (works on a public one too). Callers keep the key; the bytes
        are readable only through this service's credentials."""
        await self.ensure_bucket()
        await asyncio.to_thread(self._upload_sync, key, data, content_type)

    def _log_context(self, key: str) -> dict:
        """A private bucket's object keys are not logged (they address
        non-public assets); public-bucket behaviour is unchanged."""
        return {"key": key} if self._public_read else {"bucket": self._bucket}

    def _upload_sync(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            self._bucket, key, io.BytesIO(data), length=len(data), content_type=content_type
        )

    async def download(self, *, key: str, max_bytes: int) -> bytes | None:
        """Reads one object, refusing to buffer more than `max_bytes`
        (checked via `stat_object` first, then again on the bytes actually
        read). Returns `None` for a missing/oversized/unreadable object —
        never raises, so an optional asset (e.g. a brand logo) can never
        fail the caller's request."""
        try:
            return await asyncio.to_thread(self._download_sync, key, max_bytes)
        except Exception:  # noqa: BLE001 - optional read, never surfaced
            logger.warning("storage.download_failed", extra=self._log_context(key))
            return None

    def _download_sync(self, key: str, max_bytes: int) -> bytes | None:
        stat = self._client.stat_object(self._bucket, key)
        if stat.size is not None and stat.size > max_bytes:
            return None
        response = self._client.get_object(self._bucket, key)
        try:
            data = response.read(max_bytes + 1)
        finally:
            response.close()
            response.release_conn()
        return data if len(data) <= max_bytes else None

    async def download_strict(self, *, key: str, max_bytes: int) -> bytes | None:
        """Like `download`, but tells "not there" from "could not be read":
        `None` ONLY when MinIO itself answered that this key does not exist.
        Everything else raises `StorageOperationError` — connection, timeout,
        credentials, an incomplete body, and a missing BUCKET too (a wrong or
        unrestored store says nothing about one object). An object above
        `max_bytes` raises `StoredObjectTooLargeError`.

        Reads with GET alone: a HEAD answer has no body, so the SDK reports a
        missing bucket as a missing key."""
        try:
            return await asyncio.to_thread(self._download_strict_sync, key, max_bytes)
        except StoredObjectTooLargeError:
            raise
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject"):
                return None
            logger.warning("storage.download_failed", extra={**self._log_context(key), "code": exc.code})
            raise StorageOperationError(f"reading an object failed in bucket {self._bucket}") from exc
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed error
            logger.warning("storage.download_failed", extra={**self._log_context(key), "error_type": type(exc).__name__})
            raise StorageOperationError(f"reading an object failed in bucket {self._bucket}") from exc

    def _download_strict_sync(self, key: str, max_bytes: int) -> bytes:
        response = self._client.get_object(self._bucket, key)
        try:
            data = response.read(max_bytes + 1)
            declared = response.headers.get("Content-Length")
        finally:
            response.close()
            response.release_conn()
        if len(data) > max_bytes:
            raise StoredObjectTooLargeError(f"an object in bucket {self._bucket} is larger than allowed")
        if declared is not None and int(declared) != len(data):
            raise StorageOperationError(f"an object in bucket {self._bucket} was only partly read")
        return data

    async def delete(self, *, key: str) -> None:
        """Best-effort: callers must never fail a request over cleanup."""
        try:
            await asyncio.to_thread(self._client.remove_object, self._bucket, key)
        except Exception:  # noqa: BLE001 - best-effort cleanup, never surfaced to the caller
            logger.warning("storage.delete_failed", extra=self._log_context(key))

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

    # ------------------------------------------------------------------
    # Strict deletion (Sendlo V1.1.3 account deletion). Unlike `delete` /
    # `delete_many` above — deliberately best-effort for request paths that
    # must never fail over cleanup — these RAISE on any failure, because an
    # account-deletion step must never report success while an object may
    # still exist. Deleting a key that does not exist succeeds (S3
    # semantics), so they are idempotent and safe to retry. Neither ever
    # logs object contents; failures report only the bucket and a count.
    # ------------------------------------------------------------------
    async def list_keys(self, *, prefix: str) -> list[str]:
        """Every object key under `prefix` (recursive). An absent bucket
        has no keys. Raises `StorageOperationError` on any other failure."""
        if not prefix:
            raise ValueError("refusing to list an entire bucket: prefix is required")

        def _list() -> list[str]:
            if not self._client.bucket_exists(self._bucket):
                return []
            return [obj.object_name for obj in self._client.list_objects(self._bucket, prefix=prefix, recursive=True)]

        try:
            return await asyncio.to_thread(_list)
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed error
            raise StorageOperationError(f"listing objects failed in bucket {self._bucket}") from exc

    async def delete_strict(self, *, keys: list[str]) -> int:
        """Delete `keys`; return how many were requested. Raises
        `StorageOperationError` if the call fails or MinIO reports any
        per-object error."""
        keys = [k for k in dict.fromkeys(keys) if k]
        if not keys:
            return 0

        def _delete() -> list:
            if not self._client.bucket_exists(self._bucket):
                return []
            return list(self._client.remove_objects(self._bucket, [DeleteObject(k) for k in keys]))

        try:
            errors = await asyncio.to_thread(_delete)
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed error
            raise StorageOperationError(f"deleting objects failed in bucket {self._bucket}") from exc
        if errors:
            raise StorageOperationError(f"{len(errors)} object deletion(s) failed in bucket {self._bucket}")
        return len(keys)

    async def delete_prefix_strict(self, *, prefix: str) -> int:
        """Delete every object under `prefix`; return how many existed."""
        keys = await self.list_keys(prefix=prefix)
        await self.delete_strict(keys=keys)
        return len(keys)

    async def is_publicly_readable(self) -> bool:
        """True iff the bucket currently carries any policy granting
        anonymous access. A verification hook (used by deployment checks and
        tests), not a code path any request depends on. Never raises: an
        unreadable/absent policy means "not public"."""
        try:
            policy = await asyncio.to_thread(self._client.get_bucket_policy, self._bucket)
        except Exception:  # noqa: BLE001 - no policy configured => private
            return False
        try:
            doc = json.loads(policy)
        except (TypeError, ValueError):
            return False
        for statement in doc.get("Statement", []):
            principal = statement.get("Principal", {})
            anonymous = principal == "*" or (
                isinstance(principal, dict) and "*" in (principal.get("AWS") or [])
            )
            if statement.get("Effect") == "Allow" and anonymous:
                return True
        return False

    def key_from_url(self, url: str | None) -> str | None:
        """Recovers the object key from a previously-stored public URL, so
        the old object can be deleted on replace. Returns `None` for
        anything not shaped like one of our own URLs — never raises.
        """
        if not url or not url.startswith(f"{self._public_base_url}/"):
            return None
        return url[len(self._public_base_url) + 1 :]
