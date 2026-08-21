"""Persistence for `GmbBusinessContext` — one row per location, admin-managed."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business_context import GmbBusinessContext


class BusinessContextRepository:
    """CRUD access to the `gmb.gmb_business_context` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_location_id(self, gmb_location_id: uuid.UUID) -> GmbBusinessContext | None:
        stmt = select(GmbBusinessContext).where(GmbBusinessContext.gmb_location_id == gmb_location_id)
        return await self._session.scalar(stmt)

    async def upsert(self, *, gmb_location_id: uuid.UUID, admin_id: uuid.UUID | None, **fields) -> GmbBusinessContext:
        context = await self.get_by_location_id(gmb_location_id)
        if context is None:
            context = GmbBusinessContext(gmb_location_id=gmb_location_id)
            self._session.add(context)

        for field, value in fields.items():
            setattr(context, field, value)
        context.created_by_admin_id = admin_id

        await self._session.flush()
        return context
