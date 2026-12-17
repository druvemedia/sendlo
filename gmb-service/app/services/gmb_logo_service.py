"""GMB-10D.2: an owner's brand logo for ONE GMB location.

Ownership: the logo belongs to the location's `GmbBusinessContext`
(`logo_object_key`), authorised by the same `user_id` -> account -> location
check every other location endpoint uses. There is no shared/brand entity and
no Review Service involvement: the Review Collector's business logo is a
separate asset that GMB never reads.

Upload order (the old object is never removed before the new state is
durable):
  1. authorise the location (404 for an unknown/unowned one — no existence
     leak);
  2. validate + normalise the upload into a clean PNG (`logo_normalizer`);
  3. write the new object to the PRIVATE logo bucket under a fresh
     `{location_id}/{uuid}.png` key;
  4. point `logo_object_key` at it and COMMIT;
  5. only then best-effort delete the previous object.
If the commit fails the just-written object is cleaned up (best-effort) so a
failed request cannot leave an unreferenced object behind. Existing generated
thumbnails are untouched: they keep their pixels.

Retention: the logo is owner-provided (not Google Content), so no age-based
expiry applies — it lives until replaced or removed.

GMB-12G-2: deterministic local processing (`image/logo_processing.py`, Pillow
only — never an AI/provider call, never sent anywhere). The normalised PNG stays
the ORIGINAL; a derived composite-ready `{location}/{uuid}.cutout.png` is written
beside it when processing yields one (TRANSPARENT_ORIGINAL / BACKGROUND_REMOVED),
plus status / content luminance / content box on the context row. Upload order:
normalise -> process -> write original -> write cutout -> persist key + metadata ->
COMMIT -> delete the previous original AND previous cutout. Remove clears the key
and every derived field in one write, then deletes both objects after commit.
Processing problems never fail an upload: the logo is stored with status FAILED
(undecodable/no content) or, if only the cutout could not be STORED, with no
processing metadata so it is derived again lazily. Logos stored before 12G-2 are
derived lazily, once, by `ensure_logo_derived` on first image use.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.image.image_storage import PostImageStore, logo_cutout_key_for
from app.services.image.logo_normalizer import LogoValidationError, normalize_logo
from app.services.image.logo_processing import LogoProcessingResult, process_logo
from app.services.image.processing_pool import image_processing_slot
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.logo")

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Generic, content-free messages: the response never echoes what was uploaded.
_MESSAGES = {
    "empty": "The uploaded file is empty",
    "markup_not_image": "File is not a valid image",
    "not_an_image": "File is not a valid image",
    "corrupt_image": "File is not a valid image",
    "unsupported_format": "Unsupported image format — use JPEG, PNG or WEBP",
    "too_small": "Image is too small",
    "too_large_dimensions": "Image dimensions are too large",
    "too_many_pixels": "Image dimensions are too large",
    "too_complex": "Image is too complex to store as a logo",
}


class GmbLogoService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        location_repo: GmbLocationRepository,
        context_repo: BusinessContextRepository,
        store: PostImageStore,
    ) -> None:
        self._db = db
        self._settings = settings
        self._locations = location_repo
        self._contexts = context_repo
        self._store = store

    async def _require_owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID):
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location

    async def upload(self, *, user_id: uuid.UUID, location_id: uuid.UUID, raw: bytes) -> GmbBusinessContext:
        location = await self._require_owned_location(user_id=user_id, location_id=location_id)
        s = self._settings
        try:
            async with image_processing_slot() as run:  # off the event loop (audit PH-05)
                logo = await run(
                    normalize_logo,
                    raw,
                    max_input_dimension=s.gmb_logo_max_input_dimension,
                    max_dimension=s.gmb_logo_max_dimension,
                    min_dimension=s.gmb_logo_min_dimension,
                    max_output_bytes=s.gmb_post_image_logo_max_bytes,
                )
                processed = await run(process_logo, logo.data)  # GMB-12G-2: local, deterministic, never raises
        except LogoValidationError as exc:
            logger.info("gmb_logo.rejected", extra={"location_id": str(location.id), "reason": exc.reason})
            raise ValidationException(_MESSAGES.get(exc.reason, "File is not a valid image")) from None

        key = self._store.logo_key_for(location.id)
        try:
            await self._store.upload_logo(key=key, data=logo.data)
        except Exception:  # noqa: BLE001 - never surface storage internals
            logger.warning("gmb_logo.store_failed", extra={"location_id": str(location.id)})
            raise ExternalServiceException("Logo storage is unavailable") from None
        cutout_key = await _store_cutout(self._store, key, processed, location_id=location.id)

        try:
            context, previous_key, previous_cutout = await self._contexts.replace_logo(
                gmb_location_id=location.id, key=key, **_metadata(processed, cutout_key)
            )
            await self._db.commit()
        except Exception:
            await self._safe_rollback()
            await self._store.delete_logo(key=key)  # nothing points at it; don't leak it
            if cutout_key:
                await self._store.delete_logo(key=cutout_key)
            raise

        for old in (previous_key, previous_cutout):  # best-effort, only after commit
            if old and old not in (key, cutout_key):
                await self._store.delete_logo(key=old)
        logger.info("gmb_logo.uploaded", extra={
            "location_id": str(location.id), "logo_mode": _mode(processed, cutout_key),
        })
        return context

    async def remove(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbBusinessContext | None:
        """Idempotent: removing a logo that is not set (or from a location that
        has no context yet) succeeds without creating anything."""
        location = await self._require_owned_location(user_id=user_id, location_id=location_id)
        context = await self._contexts.get_by_location_id(location.id)
        if context is None or not context.logo_object_key:
            return context
        context, previous_key, previous_cutout = await self._contexts.replace_logo(
            gmb_location_id=location.id, key=None
        )
        await self._db.commit()
        for old in (previous_key, previous_cutout):
            if old:
                await self._store.delete_logo(key=old)  # best-effort, after commit
        logger.info("gmb_logo.removed", extra={"location_id": str(location.id)})
        return context

    async def preview(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> bytes:
        """GMB-12G-4: the logo the owner's posts will use, for the owner only —
        the derived cutout, else the normalised original. Streamed through the
        backend from the PRIVATE bucket (never a URL, never a key). The objects
        are looked up from THIS location's own row, so it can never fetch any
        other object. Read-only: no processing, no writes. 404 when none."""
        location = await self._require_owned_location(user_id=user_id, location_id=location_id)
        context = await self._contexts.get_by_location_id(location.id)
        if context is not None and context.logo_object_key:
            for key in (context.logo_cutout_object_key, context.logo_object_key):
                if not key:
                    continue
                data = await self._store.download_logo(
                    key=key, max_bytes=self._settings.gmb_post_image_logo_max_bytes
                )
                if data and data.startswith(_PNG_SIGNATURE):  # every stored logo is a PNG
                    return data
        raise NotFoundException("No logo is set for this location")

    async def _safe_rollback(self) -> None:
        try:
            await self._db.rollback()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------
# GMB-12G-2: shared helpers (upload + lazy derivation)
# ----------------------------------------------------------------------
_COLUMNS = {
    "cutout_key": "logo_cutout_object_key", "processing_status": "logo_processing_status",
    "luminance": "logo_luminance", "content_box": "logo_content_box",
}


def _metadata(processed: LogoProcessingResult, cutout_key: str | None) -> dict:
    """Context columns for a processing result. A derived asset that could not be
    STORED leaves everything unset, so the logo is derived again lazily later."""
    if processed.derived_png is not None and cutout_key is None:
        return {}
    return {
        "cutout_key": cutout_key,
        "processing_status": processed.status,
        "luminance": processed.luminance,
        "content_box": processed.box.as_dict() if processed.box else None,
    }


def _mode(processed: LogoProcessingResult, cutout_key: str | None) -> str:
    if processed.derived_png is not None and cutout_key is None:
        return "deferred"
    return processed.mode


async def _store_cutout(store: PostImageStore, key: str, processed: LogoProcessingResult, *, location_id) -> str | None:
    if processed.derived_png is None:
        return None
    cutout_key = logo_cutout_key_for(key)
    try:
        await store.upload_logo(key=cutout_key, data=processed.derived_png)
    except Exception:  # noqa: BLE001 - an enhancement never fails the logo
        logger.warning("gmb_logo.cutout_store_failed", extra={"location_id": str(location_id)})
        return None
    return cutout_key


async def ensure_logo_derived(
    *, db: AsyncSession, store: PostImageStore, settings: Settings, context: GmbBusinessContext | None
) -> tuple[GmbBusinessContext | None, dict[str, bytes]]:
    """GMB-12G-2: derive a logo stored before 12G-2 (status NULL) ONCE, on first
    image use. Never raises. Concurrency: the context row is re-read FOR UPDATE and
    re-checked, so concurrent first uses serialise on it and only the first one
    processes (the cutout key is also deterministic per original). Commits.

    Returns `(context, already_read)`: the objects this call read/wrote, by key, so
    the caller never downloads the same logo twice in one generation."""
    if context is None or not context.logo_object_key or context.logo_processing_status is not None:
        return context, {}
    location_id = context.gmb_location_id
    cutout_key = None
    try:
        await db.refresh(context, with_for_update=True)
        key = context.logo_object_key
        if not key or context.logo_processing_status is not None:  # someone else got here first
            await db.commit()
            return context, {}
        data = await store.download_logo(key=key, max_bytes=settings.gmb_post_image_logo_max_bytes)
        processed = process_logo(data)
        cutout_key = await _store_cutout(store, key, processed, location_id=location_id)
        for field, value in _metadata(processed, cutout_key).items():
            setattr(context, _COLUMNS[field], value)
        await db.commit()
        already = {key: data} if data else {}
        if cutout_key and processed.derived_png is not None:
            already[cutout_key] = processed.derived_png
        logger.info("gmb_logo.derived", extra={
            "location_id": str(location_id), "logo_mode": _mode(processed, cutout_key),
        })
        return context, already
    except Exception:  # noqa: BLE001 - the logo stays usable as-is; retried next time
        logger.warning("gmb_logo.derive_failed", extra={"location_id": str(location_id)})
        if cutout_key:
            await store.delete_logo(key=cutout_key)
        try:
            await db.rollback()
            await db.refresh(context)  # the rollback expired it; never hand back an expired row
        except Exception:  # noqa: BLE001
            return None, {}
    return context, {}
