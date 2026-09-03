"""Business logic for `Business` CRUD. Every method is `user_id`-scoped —
a caller can only ever act on businesses they own."""

import uuid

from app.models.business import Business
from app.repositories.business_repository import BusinessRepository
from sendlo_shared.exceptions import NotFoundException


class BusinessService:
    def __init__(self, *, business_repo: BusinessRepository) -> None:
        self._businesses = business_repo

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        description: str | None = None,
        niche: str | None = None,
    ) -> Business:
        return await self._businesses.create(
            user_id=user_id, name=name, description=description, niche=niche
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
        for key in ("name", "description", "niche", "is_active"):
            if key in fields and fields[key] is not None:
                setattr(business, key, fields[key])
        return business

    async def delete(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> None:
        business = await self.get(user_id=user_id, business_id=business_id)
        await self._businesses.delete(business)
