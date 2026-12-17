"""GMB-PHOTOS-1: owner-uploaded business photos -> the location's Google media.

Two halves, one module (the ONLY caller of the Google media write/list methods —
boundary-tested):

`GmbLocationPhotoService` (API)
  * `upload_batch` — files are handled ONE AT A TIME (at most one raw file and its
    re-encoded copy in memory): stream-hash -> size cap -> duplicate check -> decode +
    re-encode (`photo_normalizer`) -> private store. Every file gets its own result;
    one bad file never fails the others. Rows are inserted in per-photo savepoints so
    a concurrent duplicate only rejects that file. Nothing touches Google here — the
    worker uploads. Optional `Idempotency-Key`: a resend with the same files replays
    the original batch; the same key with different files is a 409.
  * `retry`, `delete_local`, `delete_from_google`, `sync`, listing and preview.

`LocationPhotoPublisher` (worker, one claimed photo per run)
  startUpload -> byte upload -> [commit `google_create_started_at`] -> media.create.
  Before the create is sent nothing visible exists on Google, so a transient failure
  (429 / 5xx / network) is re-queued with backoff up to `max_attempts`. Once the
  create was sent, an ambiguous outcome (timeout / 5xx / malformed response) becomes
  UNKNOWN and is NEVER retried automatically: `media.create` has no idempotency key.
  A definitive rejection (400/422) is a permanent FAILED. A 401 gets one forced token
  refresh and one retry of the same step (a 401 means the step did nothing).
  Sendlo's own store being unreachable is transient too (audit PH-01); only its
  confirmed "no such object" is `LOCAL_COPY_MISSING`. A photo whose uploader no longer
  owns the Google account is never sent (audit XS-01).

Google failures are logged with ids only — never tokens, keys, URLs or file content.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import GMB_LOCATION_PHOTO_CATEGORIES
from app.models.enums import GmbLocationPhotoStatus as S
from app.models.gmb_location_photo import GmbLocationPhoto, GmbLocationPhotoBatch
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_photo_repository import GmbLocationPhotoRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.gmb_post_publication_verification import parse_google_time
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleInvalidRequestError,
    GoogleOAuthError,
    GoogleOAuthGrantInvalidError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.image.photo_normalizer import PHOTO_REJECTION_MESSAGES, PhotoValidationError, normalize_photo
from app.services.image.photo_storage import LocationPhotoStore
from app.services.image.processing_pool import image_processing_slot
from app.services.series_idempotency import key_hash
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    ValidationException,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.storage import StorageOperationError, StoredObjectTooLargeError
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.location_photos")

_HASH_CHUNK = 1024 * 1024
_FILENAME_MAX = 255

# reason -> (owner-facing message, owner may retry)
FAILURES: dict[str, tuple[str, bool]] = {
    "GOOGLE_REJECTED": ("Google rejected this photo", False),
    "GOOGLE_PERMISSION_DENIED": ("Google denied permission to add photos to this location", True),
    "GOOGLE_AUTH_FAILED": ("Google rejected the account's authorization; reconnect the Google account and retry", True),
    "GOOGLE_RATE_LIMITED": ("Google is rate limiting uploads; retry later", True),
    "GOOGLE_UNAVAILABLE": ("Google could not be reached; retry later", True),
    "LOCATION_UNAVAILABLE": ("This location is not available on Google right now; retry later", True),
    "ACCOUNT_DISCONNECTED": ("The Google account is disconnected; reconnect it and retry", True),
    "LOCAL_COPY_MISSING": ("The stored photo is missing; upload it again", False),
    "LOCAL_COPY_UNUSABLE": ("The stored photo can't be used; upload it again", False),
    "STORAGE_UNAVAILABLE": ("The stored photo could not be read right now; retry later", True),
    "OWNERSHIP_CHANGED": (
        "The Google account moved to another Sendlo user before this photo was uploaded; upload it again", False,
    ),
    "CREATE_OUTCOME_UNKNOWN": (
        "Google may or may not have added this photo (the request timed out); check the profile before retrying",
        True,
    ),
}


def _error(exc_cls, message: str, reason: str):
    return exc_cls(message, errors=[{"code": exc_cls.error_code, "message": message, "reason": reason}])


def _google_action_error(exc: Exception, message: str, reason: str):
    """The API error for a failed owner-triggered Google action: 409 +
    GOOGLE_AUTH_FAILED for a dead refresh grant (already retired by
    `GmbOAuthService._refresh`), otherwise the existing 502."""
    if isinstance(exc, GoogleOAuthGrantInvalidError):
        return GoogleOAuthGrantInvalidError(
            message,
            grant_type=exc.grant_type,
            errors=[{"code": GoogleOAuthGrantInvalidError.error_code, "message": message, "reason": reason}],
        )
    return _error(ExternalServiceException, message, reason)


class PhotoIdempotencyKeyMismatch(ConflictException):
    error_code = "IDEMPOTENCY_KEY_MISMATCH"

    def __init__(self) -> None:
        super().__init__(
            "This Idempotency-Key was already used for a different photo upload; use a new key for a new upload",
            errors=[{"code": self.error_code, "message": "Idempotency-Key reused with different files"}],
        )


def safe_filename(name: str | None) -> str | None:
    """Display-only: the last path segment, control characters removed, capped."""
    if not name:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in base if ch >= " " and ch != "\x7f").strip()
    return cleaned[:_FILENAME_MAX] or None


async def _stream_digest(upload) -> tuple[str, int]:
    """SHA-256 + size of an upload, read in chunks (constant memory)."""
    await upload.seek(0)
    digest, size = hashlib.sha256(), 0
    while chunk := await upload.read(_HASH_CHUNK):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def request_fingerprint(category: str, digests: list[str]) -> str:
    return hashlib.sha256(f"v1|{category}|{','.join(digests)}".encode()).hexdigest()


@dataclass
class BatchResult:
    batch: GmbLocationPhotoBatch
    photos: list[GmbLocationPhoto]
    replayed: bool = False


@dataclass
class SyncResult:
    checked: int  # Sendlo photos holding a Google name when the sync started
    still_on_google: int  # confirmed present (in the list, or `media.get` 200)
    removed: int  # confirmed gone (`media.get` 404) and marked REMOVED
    not_checked: int  # left unchanged: published within SYNC_RECENT_GRACE, or changed meanwhile
    google_media_total: int


# A photo published this recently is never judged by a sync: Google's media list may not
# show a just-created item yet (its consistency is not documented, so none is assumed).
SYNC_RECENT_GRACE = timedelta(minutes=10)


async def _call_with_auth_retry(oauth, account, step):
    """`step(token)`; on a 401 force ONE refresh and retry the same step once. A 401
    means Google did nothing, so retrying the identical step is always safe."""
    token = await oauth.get_valid_access_token(account)
    try:
        return await step(token)
    except GoogleAuthExpiredError:
        token = await oauth.force_refresh_access_token(account)
        return await step(token)


# ======================================================================
# API side
# ======================================================================
class GmbLocationPhotoService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        location_repo: GmbLocationRepository,
        account_repo: GmbAccountRepository,
        photo_repo: GmbLocationPhotoRepository,
        store: LocationPhotoStore,
        oauth_service,
        google_client,
    ) -> None:
        self._db = db
        self._settings = settings
        self._locations = location_repo
        self._accounts = account_repo
        self._photos = photo_repo
        self._store = store
        self._oauth = oauth_service
        self._google = google_client

    # ---------------------------------------------------------------- guards
    def _require_enabled(self) -> None:
        if not self._settings.gmb_location_photos_enabled:
            raise _error(ConflictException, "Business photo upload is not enabled", "FEATURE_DISABLED")

    async def _owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=utcnow())
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location

    @staticmethod
    def _require_on_google(location) -> None:
        if not location.enabled or not location.google_location_resource:
            raise _error(
                ConflictException,
                "This location must be enabled and synced with Google before photos can be added",
                "LOCATION_NOT_READY",
            )

    async def _connected_account(self, location):
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise _error(ConflictException, "Google account is not connected; reconnect it first", "ACCOUNT_DISCONNECTED")
        return account

    async def _photo(self, *, location, photo_id: uuid.UUID, for_update: bool = False) -> GmbLocationPhoto:
        photo = await self._photos.get(photo_id=photo_id, location_id=location.id, for_update=for_update)
        if photo is None:
            raise NotFoundException("Photo not found")
        return photo

    # ---------------------------------------------------------------- upload
    async def upload_batch(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, category: str, files: list, idempotency_key: str | None
    ) -> BatchResult:
        self._require_enabled()
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        self._require_on_google(location)
        loc_id = location.id  # plain value: a rollback below expires `location`
        s = self._settings
        if category not in GMB_LOCATION_PHOTO_CATEGORIES:
            raise ValidationException(f"category must be one of: {', '.join(GMB_LOCATION_PHOTO_CATEGORIES)}")
        if not files:
            raise ValidationException("Add at least one photo")
        if len(files) > s.gmb_location_photo_max_files_per_batch:
            raise ValidationException(f"Upload at most {s.gmb_location_photo_max_files_per_batch} photos per request")

        digests = [await _stream_digest(f) for f in files]
        fingerprint = request_fingerprint(category, [d for d, _ in digests])
        hashed_key = key_hash(idempotency_key) if idempotency_key else None
        if hashed_key:
            existing = await self._photos.find_batch_by_key(user_id=user_id, location_id=loc_id, key_hash=hashed_key)
            if existing is not None:
                return await self._replay(existing, fingerprint)

        batch = GmbLocationPhotoBatch(
            id=uuid.uuid4(), gmb_location_id=loc_id, created_by_user_id=user_id, category=category,
            file_count=len(files), rejected=[], idempotency_key_hash=hashed_key,
            request_fingerprint=fingerprint if hashed_key else None,
        )
        rejected: list[dict] = []
        pending: list[GmbLocationPhoto] = []
        seen: set[str] = set()

        def reject(index: int, filename: str | None, reason: str) -> None:
            rejected.append({"index": index, "filename": filename, "reason": reason,
                             "message": PHOTO_REJECTION_MESSAGES.get(reason, "The file could not be used")})

        for index, (upload, (sha, size)) in enumerate(zip(files, digests)):
            filename = safe_filename(getattr(upload, "filename", None))
            if size == 0:
                reject(index, filename, "empty")
                continue
            if size > s.gmb_location_photo_upload_max_bytes:
                reject(index, filename, "too_large_file")
                continue
            if sha in seen or await self._photos.active_sha256_exists(location_id=loc_id, sha256=sha):
                reject(index, filename, "duplicate")
                continue
            seen.add(sha)
            await self._db.commit()  # end the read transaction: no connection is held while waiting for a slot
            try:
                async with image_processing_slot() as run:  # off the event loop, bounded (audit PH-05)
                    await upload.seek(0)
                    photo = await run(
                        normalize_photo,
                        await upload.read(size + 1),  # bounded: `size` was measured and capped above
                        max_input_dimension=s.gmb_location_photo_max_input_dimension,
                        max_dimension=s.gmb_location_photo_max_dimension,
                        min_dimension=s.gmb_location_photo_min_dimension,
                        min_bytes=s.gmb_location_photo_min_bytes,
                        max_bytes=s.gmb_location_photo_max_bytes,
                    )
            except PhotoValidationError as exc:
                logger.info("gmb_photo.rejected", extra={"location_id": str(loc_id), "reason": exc.reason})
                reject(index, filename, exc.reason)
                continue
            photo_id = uuid.uuid4()
            key = self._store.key_for(loc_id, photo_id)
            try:
                await self._store.store(key=key, data=photo.data)
            except Exception:  # noqa: BLE001 - never surface storage internals
                logger.warning("gmb_photo.store_failed", extra={"location_id": str(loc_id)})
                reject(index, filename, "storage_unavailable")
                continue
            pending.append(GmbLocationPhoto(
                id=photo_id, gmb_location_id=loc_id, batch_id=batch.id, batch_index=index,
                uploaded_by_user_id=user_id, category=category, status=S.QUEUED.value, object_key=key,
                content_sha256=sha, original_filename=filename, width=photo.width, height=photo.height,
                size_bytes=len(photo.data), attempt_count=0,
            ))

        stored_keys = [p.object_key for p in pending]
        try:
            async with self._db.begin_nested():
                self._db.add(batch)
                await self._db.flush()
        except IntegrityError:
            # A concurrent request with the same Idempotency-Key committed first.
            await self._db.rollback()
            await self._delete_objects(stored_keys)
            existing = await self._photos.find_batch_by_key(user_id=user_id, location_id=loc_id, key_hash=hashed_key)
            if existing is None:  # pragma: no cover - only the key index can collide here
                raise
            return await self._replay(existing, fingerprint)

        accepted: list[GmbLocationPhoto] = []
        for photo in pending:
            try:
                async with self._db.begin_nested():
                    self._db.add(photo)
                    await self._db.flush()
                accepted.append(photo)
            except IntegrityError:  # the same file was queued concurrently by another request
                await self._store.delete(key=photo.object_key)
                reject(photo.batch_index, photo.original_filename, "duplicate")
        batch.rejected = sorted(rejected, key=lambda r: r["index"])
        try:
            await self._db.commit()
        except Exception:
            await self._safe_rollback()
            await self._delete_objects([p.object_key for p in accepted])  # nothing points at them
            raise
        logger.info("gmb_photo.batch_created", extra={
            "location_id": str(loc_id), "batch_id": str(batch.id),
            "accepted": len(accepted), "rejected": len(batch.rejected),
        })
        return BatchResult(batch=batch, photos=accepted)

    async def _replay(self, batch: GmbLocationPhotoBatch, fingerprint: str) -> BatchResult:
        if batch.request_fingerprint != fingerprint:
            raise PhotoIdempotencyKeyMismatch()
        return BatchResult(batch=batch, photos=await self._photos.list_for_batch(batch.id), replayed=True)

    async def _delete_objects(self, keys: list[str]) -> None:
        for key in keys:
            await self._store.delete(key=key)

    async def _safe_rollback(self) -> None:
        try:
            await self._db.rollback()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- reads
    async def get_batch(self, *, user_id: uuid.UUID, location_id: uuid.UUID, batch_id: uuid.UUID) -> BatchResult:
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        batch = await self._photos.get_batch(batch_id=batch_id, location_id=location.id)
        if batch is None:
            raise NotFoundException("Upload batch not found")
        return BatchResult(batch=batch, photos=await self._photos.list_for_batch(batch.id))

    async def list_photos(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, status: str | None, page: int, page_size: int
    ) -> tuple[list[GmbLocationPhoto], int]:
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        if status is not None and status not in {x.value for x in S}:
            raise ValidationException(f"status must be one of: {', '.join(x.value for x in S)}")
        return await self._photos.list_for_location(location_id=location.id, status=status, page=page, page_size=page_size)

    async def preview(self, *, user_id: uuid.UUID, location_id: uuid.UUID, photo_id: uuid.UUID) -> bytes:
        """Owner-only bytes of Sendlo's private copy (never a URL or key). 404 once the
        copy is gone (retention / deleted)."""
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        photo = await self._photo(location=location, photo_id=photo_id)
        data = None
        if photo.object_key:
            data = await self._store.download(key=photo.object_key, max_bytes=self._settings.gmb_location_photo_max_bytes)
        if not data:
            raise NotFoundException("This photo's stored copy is no longer available")
        return data

    # ---------------------------------------------------------------- owner actions
    async def retry(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, photo_id: uuid.UUID, accept_duplicate_risk: bool
    ) -> GmbLocationPhoto:
        self._require_enabled()
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        photo = await self._photo(location=location, photo_id=photo_id, for_update=True)
        if photo.uploaded_by_user_id != user_id:  # a previous owner's photo (audit XS-01)
            raise _error(ConflictException, "This photo was added by a previous owner; upload it again", "OWNERSHIP_CHANGED")
        if photo.status == S.UNKNOWN.value:
            if not accept_duplicate_risk:
                raise _error(
                    ConflictException,
                    "Google may already have this photo; check the profile, then retry with accept_duplicate_risk=true",
                    "DUPLICATE_RISK_NOT_ACCEPTED",
                )
        elif not (photo.status == S.FAILED.value and photo.failure_retryable):
            raise _error(ConflictException, "Only a failed upload can be retried", "NOT_RETRYABLE")
        if not photo.object_key:
            raise _error(ConflictException, FAILURES["LOCAL_COPY_MISSING"][0], "LOCAL_COPY_MISSING")
        previous = photo.status
        photo.status = S.QUEUED.value
        photo.attempt_count = 0
        photo.next_attempt_at = None
        photo.google_create_started_at = None
        photo.failure_reason = photo.failure_message = photo.failure_retryable = None
        try:
            await self._db.commit()
        except IntegrityError:  # the same file was uploaded again since it failed (audit PH-02)
            await self._safe_rollback()
            raise _error(ConflictException, PHOTO_REJECTION_MESSAGES["duplicate"], "DUPLICATE") from None
        logger.info("gmb_photo.retry_requested", extra={
            "location_id": str(location.id), "photo_id": str(photo.id), "previous_status": previous,
            "duplicate_risk_accepted": previous == S.UNKNOWN.value,
        })
        return photo

    async def delete_local(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, photo_id: uuid.UUID, keep_on_google: bool
    ) -> bool:
        """Removes Sendlo's record and private copy. Never touches Google. A photo that
        is (or may be) live on Google needs `keep_on_google=true`: afterwards Sendlo can
        no longer remove it from Google. Returns whether the private copy is CONFIRMED
        deleted; if not, the record is already gone, so the orphaned object is logged
        (`gmb_photo.orphaned_private_copy`, ids only) and reported to the caller."""
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        photo = await self._photo(location=location, photo_id=photo_id, for_update=True)
        if photo.status == S.UPLOADING.value:
            raise _error(ConflictException, "This photo is being uploaded right now; try again shortly", "PHOTO_UPLOADING")
        if photo.status in (S.PUBLISHED.value, S.UNKNOWN.value) and not keep_on_google:
            raise _error(
                ConflictException,
                "This photo is (or may be) on Google. Delete it from Google first, or pass keep_on_google=true "
                "to remove only Sendlo's copy",
                "PHOTO_ON_GOOGLE",
            )
        key, status, loc_id = photo.object_key, photo.status, location.id
        await self._photos.delete_row(photo)
        await self._db.commit()
        copy_deleted = True
        if key and not await self._store.delete(key=key):  # after commit; confirmed or reported
            copy_deleted = False
            logger.warning("gmb_photo.orphaned_private_copy", extra={
                "location_id": str(loc_id), "photo_id": str(photo_id), "operation": "delete_local",
            })
        logger.info("gmb_photo.deleted_local", extra={
            "location_id": str(loc_id), "photo_id": str(photo_id), "status": status,
            "private_copy_deleted": copy_deleted,
        })
        return copy_deleted

    async def delete_from_google(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, photo_id: uuid.UUID, confirm: bool
    ) -> GmbLocationPhoto:
        self._require_enabled()
        if confirm is not True:
            raise _error(ValidationException, "Confirm that the photo should be deleted from Google", "CONFIRMATION_REQUIRED")
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        photo = await self._photo(location=location, photo_id=photo_id)
        if photo.status == S.REMOVED.value:
            return photo  # repeating the delete is a no-op success (same as posts' Google delete)
        if photo.status != S.PUBLISHED.value:
            raise _error(ConflictException, "This photo is not on Google", "NOT_ON_GOOGLE")
        if not photo.google_media_name:
            raise _error(
                ConflictException,
                "Sendlo no longer holds this photo's Google reference (kept for 30 days); delete it in Google Business Profile",
                "GOOGLE_REFERENCE_EXPIRED",
            )
        self._require_on_google(location)
        if not photo.google_media_name.startswith(f"{location.google_location_resource}/media/"):
            raise _error(ConflictException, "This photo does not belong to this location on Google", "LOCATION_MISMATCH")
        account = await self._connected_account(location)
        name = photo.google_media_name
        try:
            await _call_with_auth_retry(
                self._oauth, account, lambda token: self._google.delete_location_media(access_token=token, media_name=name)
            )
        except GoogleResourceNotFoundError:
            pass  # already gone on Google: the requested end state
        except ExternalServiceException as exc:
            reason, message = _google_action_failure(exc)
            logger.warning("gmb_photo.google_delete_failed", extra={"photo_id": str(photo.id), "reason": reason})
            raise _google_action_error(exc, message, reason) from None
        photo = await self._photo(location=location, photo_id=photo_id, for_update=True)
        if photo.status == S.PUBLISHED.value and photo.google_media_name == name:
            _mark_removed(photo, source="OWNER")
        await self._db.commit()
        logger.info("gmb_photo.deleted_from_google", extra={"location_id": str(location.id), "photo_id": str(photo.id)})
        return photo

    async def sync(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> SyncResult:
        """Read-only toward Google. Marks a Sendlo-published photo REMOVED (source SYNC)
        ONLY when Google authoritatively says that exact media item does not exist:

          1. snapshot — the candidates (PUBLISHED photos holding a Google name) are read
             BEFORE Google is asked, then the read transaction ends (no DB transaction is
             held across the Google calls). A photo published while the sync runs is not
             in the snapshot, so it can never be judged against a list fetched before it.
          2. Google — list the location's media (bounded; an incomplete scan aborts). A
             candidate missing from the list is NOT removed on that evidence (the list may
             lag or name items differently): if it was published at least
             `SYNC_RECENT_GRACE` ago it is looked up individually with `media.get`; only a
             404 counts as gone. 200 with the same name = still on Google. Any other
             outcome (timeout, 401/403, 429, 5xx, a malformed or different item) ABORTS
             the whole sync with nothing changed. Recent photos are left as they are.
          3. apply — every confirmed-gone photo is re-read FOR UPDATE and changed only if
             it is still PUBLISHED with the same Google name; one commit for all of them
             (any error rolls back everything)."""
        self._require_enabled()
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        self._require_on_google(location)
        account = await self._connected_account(location)
        loc_id, resource = location.id, location.google_location_resource
        started = utcnow()

        # --- 1. snapshot (before Google is asked) ---
        candidates = [
            (p.id, p.google_media_name, p.published_at)
            for p in await self._photos.list_linked_for_location(loc_id)
        ]
        await self._db.commit()  # end the read transaction before the network calls

        # --- 2. collect Google's answers; nothing is written in this phase ---
        prefix = f"{resource}/media/"
        recent_cutoff = started - SYNC_RECENT_GRACE
        names: set[str] = set()
        confirmed_gone: list[tuple[uuid.UUID, str]] = []
        still_on_google = not_checked = 0
        page_token: str | None = None
        try:
            for _ in range(self._settings.gmb_location_photo_sync_max_pages):
                async def _page(token, page_token=page_token):
                    return await self._google.list_location_media_page(
                        access_token=token, location_resource=resource, page_size=100, page_token=page_token
                    )

                items, page_token = await _call_with_auth_retry(self._oauth, account, _page)
                names.update(i["name"] for i in items if isinstance(i.get("name"), str))
                if not page_token:
                    break
            else:
                raise _error(ConflictException, "This location has too many photos to check completely", "LIST_INCOMPLETE")

            for photo_id, name, published_at in candidates:
                if name in names:
                    still_on_google += 1
                    continue
                if published_at is None or published_at > recent_cutoff or not name.startswith(prefix):
                    not_checked += 1  # too recent to judge, or not addressable under this location
                    continue
                try:
                    item = await _call_with_auth_retry(
                        self._oauth, account,
                        lambda token, name=name: self._google.get_location_media(access_token=token, media_name=name),
                    )
                except GoogleResourceNotFoundError:
                    confirmed_gone.append((photo_id, name))
                    continue
                if not isinstance(item, dict) or item.get("name") != name:
                    raise ExternalServiceException("Google returned an unexpected media item during sync")
                still_on_google += 1
        except ExternalServiceException as exc:
            reason, message = _google_action_failure(exc)
            logger.warning("gmb_photo.sync_aborted", extra={"location_id": str(loc_id), "reason": reason})
            await self._safe_rollback()  # nothing of this sync is applied
            raise _google_action_error(exc, message, reason) from None

        # --- 3. apply all confirmed removals in one transaction ---
        removed = 0
        try:
            for photo_id, name in confirmed_gone:
                photo = await self._photos.get(photo_id=photo_id, location_id=loc_id, for_update=True)
                if photo is not None and photo.status == S.PUBLISHED.value and photo.google_media_name == name:
                    _mark_removed(photo, source="SYNC")
                    removed += 1
                else:
                    not_checked += 1  # changed by someone else since the snapshot: left as it is
            await self._db.commit()
        except Exception:
            await self._safe_rollback()
            raise
        logger.info("gmb_photo.synced", extra={
            "location_id": str(loc_id), "checked": len(candidates), "removed": removed, "not_checked": not_checked,
        })
        return SyncResult(checked=len(candidates), still_on_google=still_on_google, removed=removed,
                          not_checked=not_checked, google_media_total=len(names))


def _mark_removed(photo: GmbLocationPhoto, *, source: str) -> None:
    photo.status = S.REMOVED.value
    photo.removed_at = utcnow()
    photo.removal_source = source
    photo.google_media_name = None
    photo.google_content_expires_at = None


def _google_action_failure(exc: Exception) -> tuple[str, str]:
    """(reason, owner message) for an owner-triggered Google action (delete / sync)."""
    if isinstance(exc, (GoogleAuthExpiredError, GoogleOAuthGrantInvalidError)):
        reason = "GOOGLE_AUTH_FAILED"
    elif isinstance(exc, GooglePermissionDeniedError):
        reason = "GOOGLE_PERMISSION_DENIED"
    elif isinstance(exc, GoogleRateLimitedError):
        reason = "GOOGLE_RATE_LIMITED"
    elif isinstance(exc, GoogleResourceNotFoundError):
        reason = "LOCATION_UNAVAILABLE"
    else:
        reason = "GOOGLE_UNAVAILABLE"
    return reason, FAILURES[reason][0]


# ======================================================================
# Worker side
# ======================================================================
def classify_upload_failure(exc: Exception, *, create_sent: bool) -> tuple[str, str]:
    """-> (kind, reason). kind: TRANSIENT (nothing created, retry automatically),
    FAILED (nothing created, owner decides), UNKNOWN (create sent, outcome ambiguous)."""
    if isinstance(exc, GoogleInvalidRequestError):
        return "FAILED", "GOOGLE_REJECTED"
    if isinstance(exc, GooglePermissionDeniedError):
        return "FAILED", "GOOGLE_PERMISSION_DENIED"
    if isinstance(exc, GoogleAuthExpiredError):
        return "FAILED", "GOOGLE_AUTH_FAILED"
    if isinstance(exc, GoogleResourceNotFoundError):
        return "FAILED", "LOCATION_UNAVAILABLE"
    if isinstance(exc, GoogleRateLimitedError):  # a definitive 429: Google created nothing
        return "TRANSIENT", "GOOGLE_RATE_LIMITED"
    # Token-endpoint failures happen BEFORE the create request is sent (the
    # access token is obtained first) or after a create Google rejected with
    # 401 — never after a create that may have succeeded, so `create_sent`
    # does not make them ambiguous. A dead grant needs the owner; anything
    # else (5xx, timeout, misconfiguration) is retried automatically.
    if isinstance(exc, GoogleOAuthGrantInvalidError):
        return "FAILED", "GOOGLE_AUTH_FAILED"
    if isinstance(exc, GoogleOAuthError):
        return "TRANSIENT", "GOOGLE_UNAVAILABLE"
    if create_sent:
        return "UNKNOWN", "CREATE_OUTCOME_UNKNOWN"
    return "TRANSIENT", "GOOGLE_UNAVAILABLE"


class LocationPhotoPublisher:
    """Publishes ONE claimed photo. Every write is conditional on the claim token."""

    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        photo_repo: GmbLocationPhotoRepository,
        location_repo: GmbLocationRepository,
        account_repo: GmbAccountRepository,
        store: LocationPhotoStore,
        oauth_service,
        google_client,
    ) -> None:
        self._db = db
        self._settings = settings
        self._photos = photo_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._store = store
        self._oauth = oauth_service
        self._google = google_client

    async def run(self, photo_id: uuid.UUID, token: uuid.UUID) -> str:
        photo = await self._photos.get_by_id(photo_id)
        if photo is None or photo.status != S.UPLOADING.value or photo.claim_token != token:
            return "claim_lost"
        location = await self._locations.get_by_id(photo.gmb_location_id, now=utcnow())  # applies content expiry
        if location is None or not location.enabled or not location.google_location_resource:
            return await self._fail(photo, token, "LOCATION_UNAVAILABLE")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            return await self._fail(photo, token, "ACCOUNT_DISCONNECTED")
        if account.user_id != photo.uploaded_by_user_id:
            return await self._fail(photo, token, "OWNERSHIP_CHANGED")
        if not photo.object_key:
            return await self._fail(photo, token, "LOCAL_COPY_MISSING")
        try:
            data = await self._store.download_strict(
                key=photo.object_key, max_bytes=self._settings.gmb_location_photo_max_bytes
            )
        except (StoredObjectTooLargeError, ValueError):
            return await self._fail(photo, token, "LOCAL_COPY_UNUSABLE")
        except StorageOperationError:
            logger.warning("gmb_photo.storage_unavailable", extra={"photo_id": str(photo.id)})
            return await self._requeue_or_fail(photo, token, "STORAGE_UNAVAILABLE", retry_after=None)
        if not data:
            return await self._fail(photo, token, "LOCAL_COPY_MISSING" if data is None else "LOCAL_COPY_UNUSABLE")

        resource = location.google_location_resource
        create_sent = False
        try:
            async def _upload(access_token):
                upload_resource = await self._google.start_media_upload(
                    access_token=access_token, location_resource=resource
                )
                await self._google.upload_media_bytes(
                    access_token=access_token, upload_resource=upload_resource, data=data, content_type="image/jpeg"
                )
                return upload_resource

            upload_resource = await _call_with_auth_retry(self._oauth, account, _upload)

            # The byte upload can take a minute: the account may have been disconnected or moved to another
            # Sendlo user meanwhile. Read fresh, because `account` still shows the state from before.
            owner = await self._accounts.connected_owner_id(account.id)
            if owner != photo.uploaded_by_user_id:
                return await self._fail(photo, token, "ACCOUNT_DISCONNECTED" if owner is None else "OWNERSHIP_CHANGED")

            # The crash-window marker is DURABLE before the create is sent.
            if not await self._photos.update_claimed(photo.id, token=token, google_create_started_at=utcnow()):
                await self._db.commit()
                return "claim_lost"
            await self._db.commit()
            create_sent = True

            async def _create(access_token):
                return await self._google.create_location_media(
                    access_token=access_token, location_resource=resource,
                    upload_resource=upload_resource, category=photo.category,
                )

            # A 401 on create means nothing was created, so the auth retry is safe here too.
            item = await _call_with_auth_retry(self._oauth, account, _create)
        except Exception as exc:  # noqa: BLE001 - classified below; never re-raised into the loop
            kind, reason = classify_upload_failure(exc, create_sent=create_sent)
            logger.warning("gmb_photo.upload_failed", extra={
                "photo_id": str(photo.id), "kind": kind, "reason": reason, "error_type": type(exc).__name__,
            })
            if kind == "TRANSIENT":
                retry_after = getattr(exc, "retry_after_seconds", None)
                return await self._requeue_or_fail(photo, token, reason, retry_after=retry_after)
            if kind == "UNKNOWN":
                return await self._finish(photo, token, S.UNKNOWN, reason)
            return await self._fail(photo, token, reason)
        return await self._published(photo, token, item, resource)

    async def _published(self, photo, token, item, resource: str) -> str:
        now = utcnow()
        name = item.get("name") if isinstance(item, dict) else None
        valid = isinstance(name, str) and name.startswith(f"{resource}/media/") and "/" not in name[len(resource) + 7:]
        created = parse_google_time(item.get("createTime")) if isinstance(item, dict) else None
        published_at = created or now
        expires = published_at + timedelta(days=self._settings.gmb_post_content_retention_days)
        if not valid or expires <= now:
            # Created on Google, but Sendlo cannot (or may no longer) keep its reference.
            name, expires = None, None
            if not valid:
                logger.warning("gmb_photo.unexpected_media_name", extra={"photo_id": str(photo.id)})
        ok = await self._photos.update_claimed(
            photo.id, token=token, status=S.PUBLISHED.value, google_media_name=name,
            google_content_expires_at=expires, published_at=published_at, google_create_started_at=None,
            claim_token=None, claimed_at=None, next_attempt_at=None,
            failure_reason=None, failure_message=None, failure_retryable=None,
        )
        await self._db.commit()
        if ok:
            logger.info("gmb_photo.published", extra={"photo_id": str(photo.id), "location_id": str(photo.gmb_location_id)})
        return "published" if ok else "claim_lost"

    async def _finish(self, photo, token, status: S, reason: str) -> str:
        message, retryable = FAILURES[reason]
        values = dict(status=status.value, claim_token=None, claimed_at=None, next_attempt_at=None,
                      failure_reason=reason, failure_message=message, failure_retryable=retryable)
        if status == S.FAILED:
            values["google_create_started_at"] = None  # a definitive outcome: nothing was created
        ok = await self._photos.update_claimed(photo.id, token=token, **values)
        await self._db.commit()
        return status.value.lower() if ok else "claim_lost"

    async def _fail(self, photo, token, reason: str) -> str:
        return await self._finish(photo, token, S.FAILED, reason)

    async def _requeue_or_fail(self, photo, token, reason: str, *, retry_after: float | None) -> str:
        s = self._settings
        if photo.attempt_count >= s.gmb_location_photo_max_attempts:
            return await self._fail(photo, token, reason)
        delay = s.gmb_location_photo_retry_base_seconds * (2 ** max(photo.attempt_count - 1, 0))
        if retry_after:
            delay = max(delay, retry_after)
        ok = await self._photos.update_claimed(
            photo.id, token=token, status=S.QUEUED.value, claim_token=None, claimed_at=None,
            google_create_started_at=None, next_attempt_at=utcnow() + timedelta(seconds=delay),
            failure_reason=reason, failure_message=FAILURES[reason][0], failure_retryable=True,
        )
        await self._db.commit()
        return "requeued" if ok else "claim_lost"
