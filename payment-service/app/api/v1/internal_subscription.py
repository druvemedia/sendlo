"""`/api/v1/internal/subscriptions` — admin-scoped, read-only, all-users
subscription listing. Consumed exclusively by admin-service. No mutation
routes — cancelling/refunding via the Admin Panel is explicitly deferred
past the MVP (Admin Panel Phase 0 audit, Section Q).

`/subscriptions/summary` (Super Admin Control Plane project, Part J3) is a
live, current-moment count of subscriptions per status — not a range query;
"how many are ACTIVE/TRIAL/PAST_DUE/... right now" is inherently a
point-in-time question, unlike the revenue summary above it."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller, get_db
from app.models.enums import SubscriptionStatus
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.internal_admin import InternalSubscriptionResponse
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/subscriptions")
async def list_subscriptions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    status_filter = None
    if status:
        try:
            status_filter = SubscriptionStatus(status)
        except ValueError as exc:
            raise ValidationException(f"Invalid status '{status}'") from exc

    items, total = await SubscriptionRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, status=status_filter
    )
    data = [InternalSubscriptionResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/subscriptions/summary")
async def get_subscriptions_summary(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    counts = await SubscriptionRepository(db).count_by_status()
    return success_response(data={"by_status": counts, "total": sum(counts.values())})
