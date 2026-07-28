"""Persistence for `Payment`. Pure CRUD — matching/creating rows from a
webhook payload is `PaymentService`'s job."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payment import Payment


class PaymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, payment_id: uuid.UUID) -> Payment | None:
        return await self._session.get(Payment, payment_id)

    async def get_by_provider_order_id(self, provider_order_id: str) -> Payment | None:
        stmt = select(Payment).where(Payment.provider_order_id == provider_order_id)
        return await self._session.scalar(stmt)

    async def get_by_provider_payment_id(self, provider_payment_id: str) -> Payment | None:
        stmt = select(Payment).where(Payment.provider_payment_id == provider_payment_id)
        return await self._session.scalar(stmt)

    async def list_for_user(self, user_id: uuid.UUID) -> list[Payment]:
        stmt = (
            select(Payment)
            .where(Payment.user_id == user_id)
            .order_by(Payment.created_at.desc())
        )
        return list(await self._session.scalars(stmt))

    async def create(self, payment: Payment) -> Payment:
        self._session.add(payment)
        await self._session.flush()
        return payment

    async def save(self, payment: Payment) -> None:
        await self._session.flush()
