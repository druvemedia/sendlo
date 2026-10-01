"""GMB-11G: owner service catalog — business logic.

Every operation resolves the location through the existing ownership chain
(`GmbLocationRepository.get_owned_by_user`: user -> connected account ->
location) and answers 404 for a location or row the caller does not own — the
same convention as every other GMB resource. A body never names a location.

Writes for one location are serialised with a row lock on that location, so the
per-location cap and the case-insensitive duplicate check cannot race; the
unique `(gmb_location_id, lower(name))` index stays the final backstop.

Owner services are Sendlo data: nothing here calls Google, and Google profile
syncs / Content retention never touch these rows (see the model docstring).
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.gmb_location import GmbLocation
from app.models.gmb_owner_service import GmbOwnerService
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.schemas.owner_service import (
    OwnerServiceItemIn,
    OwnerServiceResponse,
    OwnerServicesCreateResponse,
    OwnerServiceSkipped,
    ServiceEntryResponse,
    ServicesViewResponse,
)
from app.services.post_topic_selection import (
    SERVICE_SOURCE_BOTH,
    SERVICE_SOURCE_GOOGLE,
    SERVICE_SOURCE_OWNER,
    OwnerServiceItem,
    eligible_service_candidates,
    merged_service_candidates,
)
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("gmb-service.owner_services")

SKIP_DUPLICATE = "DUPLICATE"


class GmbOwnerServiceService:
    def __init__(
        self,
        *,
        db: AsyncSession,
        settings: Settings,
        location_repo: GmbLocationRepository,
        owner_repo: GmbOwnerServiceRepository,
    ) -> None:
        self._db = db
        self._settings = settings
        self._locations = location_repo
        self._owner = owner_repo

    async def _owned_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        # `now=` applies the existing opportunistic Content-expiry clearing, so an
        # expired Google snapshot is never presented as current.
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=utcnow())
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location

    async def _owned_row(self, *, user_id: uuid.UUID, owner_service_id: uuid.UUID) -> GmbOwnerService:
        row = await self._owner.get_by_id(owner_service_id)
        if row is None or await self._locations.get_owned_by_user(
            location_id=row.gmb_location_id, user_id=user_id
        ) is None:
            raise NotFoundException("Service not found")
        return row

    # ------------------------------------------------------------------ read
    async def view(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> ServicesViewResponse:
        """The merged read-only view: Google services (read-only) + owner services
        (editable), one entry per logical service, with computed provenance."""
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        rows = await self._owner.list_for_location(location.id)
        active = [OwnerServiceItem(name=r.name, description=r.description) for r in rows if r.active]
        by_name = {r.name.casefold(): r for r in rows}
        matched: set[str] = set()
        entries: list[ServiceEntryResponse] = []
        for g in eligible_service_candidates(location.service_items):
            folded = g.label.casefold()
            row = by_name.get(folded) if folded not in matched else None
            if row is not None:
                matched.add(folded)
            entries.append(ServiceEntryResponse(
                name=g.label,
                description=(row.description if row is not None and row.active and row.description else g.description),
                source=SERVICE_SOURCE_BOTH if row is not None else SERVICE_SOURCE_GOOGLE,
                eligible_for_auto=True,
                owner_service=OwnerServiceResponse.model_validate(row) if row is not None else None,
            ))
        for row in rows:
            if row.name.casefold() in matched:
                continue
            entries.append(ServiceEntryResponse(
                name=row.name, description=row.description, source=SERVICE_SOURCE_OWNER,
                eligible_for_auto=row.active, owner_service=OwnerServiceResponse.model_validate(row),
            ))
        entries.sort(key=lambda e: (e.name.casefold(), e.source))
        return ServicesViewResponse(
            items=entries,
            # exactly what AUTO topic selection can choose from right now
            eligible_for_auto_count=len(merged_service_candidates(location.service_items, active)),
            owner_services_count=len(rows),
            owner_services_limit=self._settings.gmb_owner_services_max_per_location,
        )

    # ----------------------------------------------------------------- write
    async def create(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, items: list[OwnerServiceItemIn]
    ) -> OwnerServicesCreateResponse:
        """One or many items (a pasted list arrives already split). Items are
        already normalised/validated by the schema. Case-insensitive duplicates
        — of an existing row or of an earlier item in the same request — are
        skipped and reported, never an error. Exceeding the per-location cap
        rejects the WHOLE request (nothing is written)."""
        location = await self._owned_location(user_id=user_id, location_id=location_id)
        await self._owner.lock_location(location.id)
        existing = await self._owner.list_for_location(location.id)
        taken = {r.name.casefold() for r in existing}
        to_create: list[tuple[str, str | None]] = []
        skipped: list[OwnerServiceSkipped] = []
        for item in items:
            folded = item.name.casefold()
            if folded in taken:
                skipped.append(OwnerServiceSkipped(name=item.name, reason=SKIP_DUPLICATE))
                continue
            taken.add(folded)
            to_create.append((item.name, item.description))
        limit = self._settings.gmb_owner_services_max_per_location
        if len(existing) + len(to_create) > limit:
            raise ValidationException(
                f"A location can have at most {limit} services in Sendlo "
                f"({len(existing)} already added, {len(to_create)} new in this request)"
            )
        rows = await self._owner.create_many(gmb_location_id=location.id, items=to_create) if to_create else []
        logger.info("gmb_owner_services.created", extra={
            "location_id": str(location.id), "created_count": len(rows), "skipped_count": len(skipped),
        })
        return OwnerServicesCreateResponse(
            created=[OwnerServiceResponse.model_validate(r) for r in rows], skipped=skipped
        )

    async def update(self, *, user_id: uuid.UUID, owner_service_id: uuid.UUID, changes: dict) -> GmbOwnerService:
        row = await self._owned_row(user_id=user_id, owner_service_id=owner_service_id)
        if "name" in changes and changes["name"].casefold() != row.name.casefold():
            await self._owner.lock_location(row.gmb_location_id)
            others = await self._owner.list_for_location(row.gmb_location_id)
            if any(o.id != row.id and o.name.casefold() == changes["name"].casefold() for o in others):
                raise ConflictException("A service with this name already exists for this location")
        for field in ("name", "description", "active"):
            if field in changes:
                setattr(row, field, changes[field])
        await self._owner.save(row)
        logger.info("gmb_owner_services.updated", extra={"owner_service_id": str(row.id), "fields": sorted(changes)})
        return row

    async def delete(self, *, user_id: uuid.UUID, owner_service_id: uuid.UUID) -> None:
        row = await self._owned_row(user_id=user_id, owner_service_id=owner_service_id)
        await self._owner.delete(row)
        logger.info("gmb_owner_services.deleted", extra={"owner_service_id": str(owner_service_id)})
