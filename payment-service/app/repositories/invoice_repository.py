"""Persistence for `Invoice`. Pure CRUD — `InvoiceService.upsert_from_payload`
owns the create-vs-update decision."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoice import Invoice


class InvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, invoice_id: uuid.UUID) -> Invoice | None:
        return await self._session.get(Invoice, invoice_id)

    async def get_by_provider_invoice_id(self, provider_invoice_id: str) -> Invoice | None:
        stmt = select(Invoice).where(Invoice.provider_invoice_id == provider_invoice_id)
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[Invoice]:
        stmt = (
            select(Invoice)
            .where(Invoice.user_id == user_id)
            .order_by(Invoice.created_at.desc())
        )
        return list(await self._session.scalars(stmt))

    async def create(self, invoice: Invoice) -> Invoice:
        self._session.add(invoice)
        await self._session.flush()
        return invoice

    async def save(self, invoice: Invoice) -> None:
        await self._session.flush()
