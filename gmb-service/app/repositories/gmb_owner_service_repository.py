"""Persistence for `GmbOwnerService` (GMB-11G). Rows only — ownership checks,
normalisation, duplicate handling and limits live in `GmbOwnerServiceService`."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.gmb_location import GmbLocation
from app.models.gmb_owner_service import GmbOwnerService


class GmbOwnerServiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_location(self, gmb_location_id: uuid.UUID) -> list[GmbOwnerService]:
        """Every owner service at the location (active or not), in a stable display
        order. Bounded by the per-location cap, so never an unbounded scan."""
        stmt = (
            select(GmbOwnerService)
            .where(GmbOwnerService.gmb_location_id == gmb_location_id)
            .order_by(func.lower(GmbOwnerService.name), GmbOwnerService.id)
        )
        return list(await self._session.scalars(stmt))

    async def list_active_for_location(self, gmb_location_id: uuid.UUID) -> list[GmbOwnerService]:
        """The ONE query topic selection/generation needs: active owner services
        at this location, in a deterministic order."""
        stmt = (
            select(GmbOwnerService)
            .where(GmbOwnerService.gmb_location_id == gmb_location_id, GmbOwnerService.active.is_(True))
            .order_by(func.lower(GmbOwnerService.name), GmbOwnerService.id)
        )
        return list(await self._session.scalars(stmt))

    async def get_by_id(self, owner_service_id: uuid.UUID) -> GmbOwnerService | None:
        return await self._session.get(GmbOwnerService, owner_service_id)

    async def lock_location(self, gmb_location_id: uuid.UUID) -> None:
        """Row-locks the location for the rest of the transaction so concurrent
        writers for the same location serialise (per-location cap + uniqueness
        check, then insert, cannot interleave)."""
        await self._session.execute(
            select(GmbLocation.id).where(GmbLocation.id == gmb_location_id).with_for_update()
        )

    async def create_many(
        self, *, gmb_location_id: uuid.UUID, items: list[tuple[str, str | None]]
    ) -> list[GmbOwnerService]:
        rows = [GmbOwnerService(gmb_location_id=gmb_location_id, name=n, description=d) for n, d in items]
        self._session.add_all(rows)
        await self._session.flush()
        for row in rows:
            await self._session.refresh(row)
        return rows

    async def save(self, row: GmbOwnerService) -> None:
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)

    async def delete(self, row: GmbOwnerService) -> None:
        await self._session.delete(row)
        await self._session.flush()
