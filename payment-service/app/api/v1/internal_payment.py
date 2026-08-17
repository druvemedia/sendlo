"""`/api/v1/internal/payments` — admin-scoped, read-only, all-users payment
listing. Consumed exclusively by admin-service. No refund-issuing route —
payment-service's own refund handling remains recording-only (driven by
Razorpay's webhook), not admin-initiated (Admin Panel Phase 0 audit,
Section Q).

`/payments/summary` (Super Admin Control Plane project, Part J3/J4) is the
LIVE-tier revenue-reconciliation endpoint: gross/refund/failed/net revenue
computed directly from this service's own `payments` table at request time
— the source of truth other services' figures must reconcile against, not
a proxy of anything precomputed elsewhere.
"""

from datetime import date as date_type

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller, get_db
from app.models.enums import PaymentStatus
from app.repositories.payment_repository import PaymentRepository
from app.schemas.internal_admin import InternalPaymentResponse
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

# Super Admin Control Plane project, Part J2: the `refunded_amount`/
# `refunded_at` columns were added by migration `a4c8e1f9d372`, deployed at
# (approximately) this timestamp — refund figures for any period entirely
# before this are incomplete (pre-existing REFUNDED rows have no recorded
# amount/timestamp), never reported as a false zero. See
# `PaymentRepository.sum_refunded_in_range`.
REFUND_DATA_COMPLETE_SINCE = "2026-08-17T00:00:00+00:00"

router = APIRouter()


async def get_date_range(
    period: str = Query("last_30_days"),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
) -> DateRange:
    try:
        return resolve_period(period=period, date_from=date_from, date_to=date_to)
    except InvalidPeriodError as exc:
        raise ValidationException(str(exc)) from exc


@router.get("/payments")
async def list_payments(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    status_filter = None
    if status:
        try:
            status_filter = PaymentStatus(status)
        except ValueError as exc:
            raise ValidationException(f"Invalid status '{status}'") from exc

    items, total = await PaymentRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, status=status_filter
    )
    data = [InternalPaymentResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/payments/summary")
async def get_payments_summary(
    date_range: DateRange = Depends(get_date_range),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Gross/refund/failed/net revenue for `date_range` — see the module
    docstring and `docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`
    Part J3 for exact definitions. All amounts in paise, single-currency
    INR (explicit `currency` field, no conversion performed)."""
    repo = PaymentRepository(db)
    gross_revenue, gross_count = await repo.sum_captured_in_range(
        date_from=date_range.date_from, date_to=date_range.date_to
    )
    refund_amount, refund_count = await repo.sum_refunded_in_range(
        date_from=date_range.date_from, date_to=date_range.date_to
    )
    failed_attempted_amount, failed_count = await repo.sum_failed_in_range(
        date_from=date_range.date_from, date_to=date_range.date_to
    )
    return success_response(
        data={
            "date_from": date_range.date_from.isoformat(),
            "date_to": date_range.date_to.isoformat(),
            "currency": "INR",
            "unit": "paise",
            "gross_revenue": gross_revenue,
            "gross_revenue_count": gross_count,
            "refund_amount": refund_amount,
            "refund_count": refund_count,
            "net_revenue": gross_revenue - refund_amount,
            "failed_attempted_amount": failed_attempted_amount,
            "failed_count": failed_count,
            "refund_data_complete_since": REFUND_DATA_COMPLETE_SINCE,
        }
    )
