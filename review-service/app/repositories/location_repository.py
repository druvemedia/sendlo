"""Persistence for `Location`. Ownership is enforced one level up
(`LocationService` resolves the parent `Business` for the caller first);
this repo only ever joins back to `business_id`."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.location import Location


class LocationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        business_id: uuid.UUID,
        name: str,
        address: str | None,
        area_served: str | None,
        google_review_url: str | None,
    ) -> Location:
        location = Location(
            business_id=business_id,
            name=name,
            address=address,
            area_served=area_served,
            google_review_url=google_review_url,
        )
        self._session.add(location)
        await self._session.flush()
        return location

    async def get_by_id(self, location_id: uuid.UUID) -> Location | None:
        return await self._session.get(Location, location_id)

    async def list_for_business(self, business_id: uuid.UUID) -> list[Location]:
        stmt = (
            select(Location)
            .where(Location.business_id == business_id)
            .order_by(Location.created_at.desc())
        )
        return list(await self._session.scalars(stmt))

    async def delete(self, location: Location) -> None:
        await self._session.delete(location)
        await self._session.flush()
