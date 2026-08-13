"""Persistence for `Payment`. Pure CRUD — matching/creating rows from a
webhook payload is `PaymentService`'s job."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PaymentStatus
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

    async def get_latest_captured_for_subscription(self, subscription_id: uuid.UUID) -> Payment | None:
        """Admin Cancel + Refund: what an admin-initiated refund actually
        refunds - the most recent successfully-captured payment tied to
        this subscription. `None` if the subscription was never actually
        paid for (e.g. still PENDING, or a Free-tier-adjacent edge case) -
        callers treat that as "nothing to refund," not an error.

        Ordered by `captured_at`, not `created_at`: `captured_at` is the
        real-world moment the payment actually completed (what "most
        recent" should mean here); `created_at` would reflect this exact
        row's own creation instant, and - inside a single Postgres
        transaction - `now()` is transaction-scoped, so two payments
        inserted in the same transaction can share an identical
        `created_at` with no defined tie-break order.
        """
        stmt = (
            select(Payment)
            .where(Payment.subscription_id == subscription_id, Payment.status == PaymentStatus.CAPTURED)
            .order_by(Payment.captured_at.desc())
            .limit(1)
        )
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

    async def list_page(
        self, *, offset: int, limit: int, status: PaymentStatus | None = None
    ) -> tuple[list[Payment], int]:
        """Admin-scoped, paginated, all-users listing — used only by
        `app/api/v1/internal_payment.py`."""
        filters = [Payment.status == status] if status is not None else []
        total = int(await self._session.scalar(select(func.count()).select_from(Payment).where(*filters)) or 0)
        stmt = select(Payment).where(*filters).order_by(Payment.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total
