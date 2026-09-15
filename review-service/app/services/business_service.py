"""Business logic for `Business` CRUD. Every method is `user_id`-scoped —
a caller can only ever act on businesses they own."""

import uuid

from app.models.business import Business
from app.repositories.business_repository import BusinessRepository
from app.repositories.catalog_repository import CatalogRepository
from app.services.business_image_service import BusinessImageService
from sendlo_shared.exceptions import NotFoundException, ValidationException


class BusinessService:
    def __init__(
        self,
        *,
        business_repo: BusinessRepository,
        catalog_repo: CatalogRepository | None = None,
        image_service: BusinessImageService | None = None,
    ) -> None:
        self._businesses = business_repo
        self._catalog = catalog_repo
        self._images = image_service

    async def _validate_niche_id(self, niche_id: uuid.UUID) -> None:
        if self._catalog is None:  # pragma: no cover - always wired via deps
            raise ValidationException("Niche catalog is unavailable")
        niche = await self._catalog.get_niche_by_id(niche_id)
        if niche is None or not niche.is_active:
            raise ValidationException("Unknown or inactive niche")

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        description: str | None = None,
        niche: str | None = None,
        niche_id: uuid.UUID | None = None,
    ) -> Business:
        if niche_id is not None:
            await self._validate_niche_id(niche_id)
        return await self._businesses.create(
            user_id=user_id,
            name=name,
            description=description,
            niche=niche,
            niche_id=niche_id,
        )

    async def list(self, *, user_id: uuid.UUID) -> list[Business]:
        return await self._businesses.list_for_user(user_id=user_id)

    async def get(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> Business:
        business = await self._businesses.get_owned(user_id=user_id, business_id=business_id)
        if business is None:
            raise NotFoundException("Business not found")
        return business

    async def update(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, fields: dict
    ) -> Business:
        business = await self.get(user_id=user_id, business_id=business_id)
        if "niche_id" in fields:
            new_niche_id = fields["niche_id"]
            if new_niche_id is not None:
                await self._validate_niche_id(new_niche_id)
            business.niche_id = new_niche_id
        for key in ("name", "description", "niche", "is_active"):
            if key in fields and fields[key] is not None:
                setattr(business, key, fields[key])
        return business

    async def delete(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> None:
        business = await self.get(user_id=user_id, business_id=business_id)
        await self._businesses.delete(business)

    def _require_image_service(self) -> BusinessImageService:
        if self._images is None:  # pragma: no cover - always wired via deps
            raise ValidationException("Business image storage is unavailable")
        return self._images

    async def upload_logo(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, raw_bytes: bytes
    ) -> Business:
        """Ownership is enforced by `get()` (404, not 403, for an
        unowned/unknown business — same as every other mutation here).
        Order matches the avatar pipeline: store the new object, THEN point
        the DB at it, THEN best-effort delete the old object — a storage
        failure never leaves the business mid-update, and the old object is
        never removed before the DB stops referencing it.
        """
        business = await self.get(user_id=user_id, business_id=business_id)
        images = self._require_image_service()
        new_url = await images.process_and_store_logo(raw_bytes=raw_bytes, business_id=business.id)
        old_url = business.logo_url
        await self._businesses.update_logo(business, url=new_url)
        await images.delete_previous(old_url=old_url)
        return business

    async def remove_logo(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> Business:
        business = await self.get(user_id=user_id, business_id=business_id)
        images = self._require_image_service()
        old_url = business.logo_url
        await self._businesses.clear_logo(business)
        await images.delete_previous(old_url=old_url)
        return business

    async def upload_welcome_image(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, raw_bytes: bytes
    ) -> Business:
        business = await self.get(user_id=user_id, business_id=business_id)
        images = self._require_image_service()
        new_url = await images.process_and_store_welcome_image(
            raw_bytes=raw_bytes, business_id=business.id
        )
        old_url = business.welcome_image_url
        await self._businesses.update_welcome_image(business, url=new_url)
        await images.delete_previous(old_url=old_url)
        return business

    async def remove_welcome_image(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> Business:
        business = await self.get(user_id=user_id, business_id=business_id)
        images = self._require_image_service()
        old_url = business.welcome_image_url
        await self._businesses.clear_welcome_image(business)
        await images.delete_previous(old_url=old_url)
        return business
