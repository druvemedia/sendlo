"""Persistence for `BusinessServiceOffering` — a business's catalog-service
adopt list. Ownership is resolved one level up (`BusinessServiceOfferingService`
loads the caller's `Business` first)."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business_service import BusinessServiceOffering


class BusinessServiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def flush(self) -> None:
        await self._session.flush()

    async def list_for_business(self, business_id: uuid.UUID) -> list[BusinessServiceOffering]:
        return list(
            await self._session.scalars(
                select(BusinessServiceOffering)
                .where(BusinessServiceOffering.business_id == business_id)
                .order_by(BusinessServiceOffering.position, BusinessServiceOffering.created_at)
            )
        )

    async def list_enabled_service_ids(self, business_id: uuid.UUID) -> list[uuid.UUID]:
        return list(
            await self._session.scalars(
                select(BusinessServiceOffering.service_id).where(
                    BusinessServiceOffering.business_id == business_id,
                    BusinessServiceOffering.is_enabled.is_(True),
                )
            )
        )

    async def get(
        self, *, business_id: uuid.UUID, service_id: uuid.UUID
    ) -> BusinessServiceOffering | None:
        return await self._session.scalar(
            select(BusinessServiceOffering).where(
                BusinessServiceOffering.business_id == business_id,
                BusinessServiceOffering.service_id == service_id,
            )
        )

    async def add(
        self, *, business_id: uuid.UUID, service_id: uuid.UUID, is_enabled: bool, position: int
    ) -> BusinessServiceOffering:
        row = BusinessServiceOffering(
            business_id=business_id,
            service_id=service_id,
            is_enabled=is_enabled,
            position=position,
        )
        self._session.add(row)
        await self._session.flush()
        return row
