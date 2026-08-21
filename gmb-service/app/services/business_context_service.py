"""Business logic for reading/writing a location's admin-managed business
context. Phase 1 constraint: manual only — nothing here ever generates or
mutates context automatically (no crawling, no AI). See
`GmbBusinessContext`'s model docstring.
"""

import uuid

from app.models.business_context import GmbBusinessContext
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.exceptions import NotFoundException


class BusinessContextService:
    def __init__(
        self,
        *,
        location_repo: GmbLocationRepository,
        context_repo: BusinessContextRepository,
    ) -> None:
        self._locations = location_repo
        self._contexts = context_repo

    async def get(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbBusinessContext | None:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._contexts.get_by_location_id(location_id)

    async def upsert(
        self,
        *,
        user_id: uuid.UUID,
        location_id: uuid.UUID,
        admin_id: uuid.UUID | None,
        **fields,
    ) -> GmbBusinessContext:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return await self._contexts.upsert(gmb_location_id=location_id, admin_id=admin_id, **fields)
