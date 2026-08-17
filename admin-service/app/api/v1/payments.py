"""`/api/v1/admin/payments/*` — read-only, proxies to payment-service's
`/api/v1/internal/payments`. Refund-issuing is explicitly deferred (Admin
Panel Phase 0 audit, Section Q) — payment-service's own refund handling is
recording-only today (webhook-driven), not admin-initiated.

`/payments/summary` (Super Admin Control Plane project, Part J) proxies
payment-service's own LIVE-tier gross/refund/failed/net revenue query —
straight passthrough, no recomputation in this service; payment-service's
`payments` table is the reconciliation source of truth."""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_payment_service_client, require_permission
from app.clients.payment_service_client import PaymentServiceClient
from app.core.config import get_settings
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/payments")
settings = get_settings()


@router.get("")
async def list_payments(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    status: str | None = Query(default=None),
    admin_id=Depends(require_permission("payments.read")),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> dict:
    result = await client.list_payments(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, status=status
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/summary")
async def get_payments_summary(
    period: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    admin_id=Depends(require_permission("payments.read")),
    client: PaymentServiceClient = Depends(get_payment_service_client),
) -> dict:
    result = await client.get_payments_summary(
        admin_user_id=str(admin_id),
        action_id=str(uuid.uuid4()),
        period=period,
        date_from=date_from,
        date_to=date_to,
    )
    return success_response(data=result.get("data"))
