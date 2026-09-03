"""Creator-console management of a business's catalog-service adopt list
(`business_services`). Every method is `user_id`-scoped through the parent
`Business`."""

import uuid
from dataclasses import dataclass

from app.models.service import Service
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.catalog_repository import CatalogRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException

_MAX_ADOPTED_SERVICES = 100


@dataclass
class OfferedService:
    service: Service
    is_enabled: bool


class BusinessServiceOfferingService:
    def __init__(
        self,
        *,
        business_repo: BusinessRepository,
        catalog_repo: CatalogRepository,
        offering_repo: BusinessServiceRepository,
    ) -> None:
        self._businesses = business_repo
        self._catalog = catalog_repo
        self._offerings = offering_repo

    async def _owned_business(self, *, user_id: uuid.UUID, business_id: uuid.UUID):
        business = await self._businesses.get_owned(user_id=user_id, business_id=business_id)
        if business is None:
            raise NotFoundException("Business not found")
        return business

    async def list_for_console(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID
    ) -> tuple[uuid.UUID | None, list[OfferedService]]:
        """Every catalog service for the business's niche, each flagged with
        whether the business currently has it enabled."""
        business = await self._owned_business(user_id=user_id, business_id=business_id)
        if business.niche_id is None:
            return None, []
        catalog = await self._catalog.list_services_for_niche(business.niche_id, active_only=True)
        enabled = set(await self._offerings.list_enabled_service_ids(business_id))
        return business.niche_id, [OfferedService(service=s, is_enabled=s.id in enabled) for s in catalog]

    async def set_enabled(
        self, *, user_id: uuid.UUID, business_id: uuid.UUID, enabled_service_ids: list[uuid.UUID]
    ) -> tuple[uuid.UUID, list[OfferedService]]:
        business = await self._owned_business(user_id=user_id, business_id=business_id)
        if business.niche_id is None:
            raise ConflictException("Set the business niche before choosing services")

        wanted = list(dict.fromkeys(enabled_service_ids))  # dedupe, keep order
        if len(wanted) > _MAX_ADOPTED_SERVICES:
            raise ValidationException(f"At most {_MAX_ADOPTED_SERVICES} services may be enabled")

        catalog = await self._catalog.list_services_for_niche(business.niche_id, active_only=True)
        catalog_ids = {s.id for s in catalog}
        unknown = [sid for sid in wanted if sid not in catalog_ids]
        if unknown:
            # Don't leak whether the id exists under another niche.
            raise NotFoundException("One or more services are not available for this business")

        existing = {o.service_id: o for o in await self._offerings.list_for_business(business_id)}
        wanted_set = set(wanted)
        for pos, sid in enumerate(wanted):
            row = existing.get(sid)
            if row is None:
                await self._offerings.add(
                    business_id=business_id, service_id=sid, is_enabled=True, position=pos
                )
            else:
                row.is_enabled = True
                row.position = pos
        for sid, row in existing.items():
            if sid not in wanted_set:
                row.is_enabled = False
        await self._offerings.flush()

        # Enabled-after-this-call is exactly `wanted_set` by construction.
        return business.niche_id, [
            OfferedService(service=s, is_enabled=s.id in wanted_set) for s in catalog
        ]
