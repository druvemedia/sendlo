"""Persistence for `Payment`. Pure CRUD — matching/creating rows from a
webhook payload is `PaymentService`'s job."""

import uuid
from datetime import date, datetime, time, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PaymentStatus
from app.models.payment import Payment


def _day_bounds_utc(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    """Inclusive UTC-day range `[date_from 00:00:00, date_to 23:59:59.999999]`
    — matches the UTC-day-boundary convention `sendlo_shared.period` already
    established for analytics-service."""
    start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
    end = datetime.combine(date_to, time.max, tzinfo=timezone.utc)
    return start, end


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

    # ------------------------------------------------------------------
    # Revenue summary (Super Admin Control Plane project, Part J3) — LIVE
    # tier: direct SQL against this service's own table at request time,
    # deliberately not pre-aggregated (see the plan doc for why LIVE and
    # AGGREGATED coexist rather than merge). Every method here is a plain
    # `SUM`/`COUNT`, used only by `app/api/v1/internal_payment.py`'s
    # `/payments/summary` route.
    # ------------------------------------------------------------------
    async def sum_captured_in_range(self, *, date_from: date, date_to: date) -> tuple[int, int]:
        """Gross revenue: money actually captured in the window, keyed by
        `captured_at` (when it happened), regardless of whether it was
        later refunded — `REFUNDED` is included on purpose (J2/J3): a
        refund in a later period must not retroactively erase this
        period's already-closed gross figure. Returns `(sum_amount, count)`.
        """
        start, end = _day_bounds_utc(date_from, date_to)
        stmt = select(func.coalesce(func.sum(Payment.amount), 0), func.count()).where(
            Payment.status.in_((PaymentStatus.CAPTURED, PaymentStatus.REFUNDED)),
            Payment.captured_at >= start,
            Payment.captured_at <= end,
        )
        row = (await self._session.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)

    async def sum_refunded_in_range(self, *, date_from: date, date_to: date) -> tuple[int, int]:
        """Refund amount actually issued in the window, keyed by
        `refunded_at`. Rows with `refunded_amount IS NULL` (refunded before
        the J2 migration added these columns) are excluded by the `SUM`
        automatically — callers must consult `refund_data_complete_since`
        (see the route) to know whether a period predates complete refund
        tracking, since this method alone can't distinguish "zero refunds"
        from "refunds happened but weren't recorded." Returns
        `(sum_refunded_amount, count)`."""
        start, end = _day_bounds_utc(date_from, date_to)
        stmt = select(func.coalesce(func.sum(Payment.refunded_amount), 0), func.count()).where(
            Payment.refunded_at.is_not(None),
            Payment.refunded_at >= start,
            Payment.refunded_at <= end,
        )
        row = (await self._session.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)

    async def sum_failed_in_range(self, *, date_from: date, date_to: date) -> tuple[int, int]:
        """Attempted (never captured) amount for FAILED payments in the
        window, keyed by `created_at` (a FAILED row never has
        `captured_at` set). No money moved — this is exposed as
        `failed_attempted_amount`, never as lost revenue. Returns
        `(sum_amount, count)`."""
        start, end = _day_bounds_utc(date_from, date_to)
        stmt = select(func.coalesce(func.sum(Payment.amount), 0), func.count()).where(
            Payment.status == PaymentStatus.FAILED,
            Payment.created_at >= start,
            Payment.created_at <= end,
        )
        row = (await self._session.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)
