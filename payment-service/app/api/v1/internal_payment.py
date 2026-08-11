"""`/api/v1/internal/payments` — admin-scoped, read-only, all-users payment
listing. Consumed exclusively by admin-service. No refund-issuing route —
payment-service's own refund handling remains recording-only (driven by
Razorpay's webhook), not admin-initiated (Admin Panel Phase 0 audit,
Section Q)."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller, get_db
from app.models.enums import PaymentStatus
from app.repositories.payment_repository import PaymentRepository
from app.schemas.internal_admin import InternalPaymentResponse
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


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
