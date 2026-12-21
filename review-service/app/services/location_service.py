"""Business logic for `Location` CRUD. Ownership is resolved through the
parent `Business` (`user_id`-scoped) on every call — a location is never
reachable except via a business the caller owns."""

import uuid

from app.models.location import Location
from app.repositories.business_repository import BusinessRepository
from app.repositories.location_repository import LocationRepository
from app.services.gmb_client import GmbServiceClient
from sendlo_shared.exceptions import NotFoundException


class LocationService:
    def __init__(
        self, *, business_repo: BusinessRepository, location_repo: LocationRepository
    ) -> None:
        self._businesses = business_repo
        self._locations = location_repo

    async def _owned_business(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> None:
        if await self._businesses.get_owned(user_id=user_id, business_id=business_id) is None:
            raise NotFoundException("Business not found")

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        business_id: uuid.UUID,
        name: str,
        address: str | None = None,
        area_served: str | None = None,
        google_review_url: str | None = None,
    ) -> Location:
        await self._owned_business(user_id=user_id, business_id=business_id)
        return await self._locations.create(
            business_id=business_id,
            name=name,
            address=address,
            area_served=area_served,
            google_review_url=google_review_url,
        )

    async def list(self, *, user_id: uuid.UUID, business_id: uuid.UUID) -> list[Location]:
        await self._owned_business(user_id=user_id, business_id=business_id)
        return await self._locations.list_for_business(business_id)

    async def get(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> Location:
        location = await self._locations.get_by_id(location_id)
        if location is None:
            raise NotFoundException("Location not found")
        await self._owned_business(user_id=user_id, business_id=location.business_id)
        return location

    async def update(self, *, user_id: uuid.UUID, location_id: uuid.UUID, fields: dict) -> Location:
        location = await self.get(user_id=user_id, location_id=location_id)
        for key in ("name", "address", "area_served", "google_review_url", "is_active"):
            if key in fields and fields[key] is not None:
                setattr(location, key, fields[key])
        return location

    async def link_google_location(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, gmb_location_id: uuid.UUID | None, gmb: GmbServiceClient
    ) -> Location:
        """Task 16. Both sides must belong to the caller: this location is checked here, the Google location by
        gmb-service, which alone knows its owner. If gmb-service can't answer, nothing is saved. Removing a link needs
        no question."""
        location = await self.get(user_id=user_id, location_id=location_id)
        if gmb_location_id is not None and not await gmb.owns_location(user_id=user_id, gmb_location_id=gmb_location_id):
            raise NotFoundException("Google location not found")
        location.gmb_location_id = gmb_location_id
        return location

    async def delete(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> None:
        location = await self.get(user_id=user_id, location_id=location_id)
        await self._locations.delete(location)
