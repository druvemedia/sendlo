"""Persistence for `Business`. Ownership is enforced here by always
filtering on `user_id` — a caller can only ever see or mutate their own
rows."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business import Business


class BusinessRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        description: str | None,
        niche: str | None,
        niche_id: uuid.UUID | None = None,
    ) -> Business:
        business = Business(
            user_id=user_id, name=name, description=description, niche=niche, niche_id=niche_id
        )
        self._session.add(business)
        await self._session.flush()
        return business

    async def get_owned(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> Business | None:
        stmt = select(Business).where(Business.id == business_id, Business.user_id == user_id)
        return await self._session.scalar(stmt)

    async def get_by_id(self, business_id: uuid.UUID) -> Business | None:
        """Unscoped lookup — only for the admin-service `/internal/*` path,
        which authenticates by shared credential, not a creator `user_id`."""
        return await self._session.get(Business, business_id)

    async def list_for_user(self, *, user_id: uuid.UUID) -> list[Business]:
        stmt = select(Business).where(Business.user_id == user_id).order_by(Business.created_at.desc())
        return list(await self._session.scalars(stmt))

    async def delete(self, business: Business) -> None:
        await self._session.delete(business)
        await self._session.flush()

    async def update_logo(self, business: Business, *, url: str) -> None:
        business.logo_url = url
        await self._session.flush()
        # `updated_at`'s `onupdate=func.now()` is a DB-computed value the
        # flush doesn't populate back onto the Python object — without this,
        # the route's later *synchronous* Pydantic `model_validate(business)`
        # would try to lazy-load it outside any async context and raise
        # `MissingGreenlet`. Refreshed here, inside the awaited repository
        # call, where an async DB round trip is safe to make.
        await self._session.refresh(business, attribute_names=["updated_at"])

    async def clear_logo(self, business: Business) -> None:
        business.logo_url = None
        await self._session.flush()
        await self._session.refresh(business, attribute_names=["updated_at"])

    async def update_welcome_image(self, business: Business, *, url: str) -> None:
        business.welcome_image_url = url
        await self._session.flush()
        await self._session.refresh(business, attribute_names=["updated_at"])

    async def clear_welcome_image(self, business: Business) -> None:
        business.welcome_image_url = None
        await self._session.flush()
        await self._session.refresh(business, attribute_names=["updated_at"])
