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
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.business_context import GmbBusinessContext
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.image.image_storage import PostImageStore
from app.services.image.logo_normalizer import LogoValidationError, normalize_logo
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.logo")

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
            logo = normalize_logo(
                raw,
                max_input_dimension=s.gmb_logo_max_input_dimension,
                max_dimension=s.gmb_logo_max_dimension,
                min_dimension=s.gmb_logo_min_dimension,
                max_output_bytes=s.gmb_post_image_logo_max_bytes,
            )
        except LogoValidationError as exc:
            logger.info("gmb_logo.rejected", extra={"location_id": str(location.id), "reason": exc.reason})
            raise ValidationException(_MESSAGES.get(exc.reason, "File is not a valid image")) from None

        key = self._store.logo_key_for(location.id)
        try:
            await self._store.upload_logo(key=key, data=logo.data)
        except Exception:  # noqa: BLE001 - never surface storage internals
            logger.warning("gmb_logo.store_failed", extra={"location_id": str(location.id)})
            raise ExternalServiceException("Logo storage is unavailable") from None

        try:
            context, previous_key = await self._contexts.set_logo_object_key(
                gmb_location_id=location.id, key=key
            )
            await self._db.commit()
        except Exception:
            await self._safe_rollback()
            await self._store.delete_logo(key=key)  # nothing points at it; don't leak it
            raise

        if previous_key and previous_key != key:
            await self._store.delete_logo(key=previous_key)  # best-effort, only after commit
        logger.info("gmb_logo.uploaded", extra={"location_id": str(location.id)})
        return context

    async def remove(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbBusinessContext | None:
        """Idempotent: removing a logo that is not set (or from a location that
        has no context yet) succeeds without creating anything."""
        location = await self._require_owned_location(user_id=user_id, location_id=location_id)
        context = await self._contexts.get_by_location_id(location.id)
        if context is None or not context.logo_object_key:
            return context
        context, previous_key = await self._contexts.set_logo_object_key(
            gmb_location_id=location.id, key=None
        )
        await self._db.commit()
        if previous_key:
            await self._store.delete_logo(key=previous_key)  # best-effort, after commit
        logger.info("gmb_logo.removed", extra={"location_id": str(location.id)})
        return context

    async def _safe_rollback(self) -> None:
        try:
            await self._db.rollback()
        except Exception:  # noqa: BLE001
            pass
