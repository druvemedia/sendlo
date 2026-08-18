"""`/api/v1/internal/subscriptions` — admin-scoped, read-only, all-users
subscription listing. Consumed exclusively by admin-service. No mutation
routes — cancelling/refunding via the Admin Panel is explicitly deferred
past the MVP (Admin Panel Phase 0 audit, Section Q).

`/subscriptions/summary` (Super Admin Control Plane project, Part J3) is a
live, current-moment count of subscriptions per status — not a range query;
"how many are ACTIVE/TRIAL/PAST_DUE/... right now" is inherently a
point-in-time question, unlike the revenue summary above it."""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller, get_db, get_service_caller
from app.models.enums import SubscriptionStatus
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.internal_admin import InternalSubscriptionResponse
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()

_EXPIRING_SOON_STATUSES = (SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL)


@router.get("/subscriptions")
async def list_subscriptions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status: str | None = Query(default=None),
    plan_id: uuid.UUID | None = Query(default=None),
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
        offset=(page - 1) * page_size, limit=page_size, status=status_filter, plan_id=plan_id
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


@router.get("/subscriptions/expiring-soon")
async def list_subscriptions_expiring_soon(
    within_days: int = Query(default=3, ge=1, le=90),
    caller=Depends(get_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Notification Platform project, Gate 6 — called directly by
    notification-service's scheduled poller (`get_service_caller`, NOT
    `get_admin_service_caller`: an unattended peer-service read, not an
    admin action; see that dependency's own docstring). `within_days` is
    the CALLER's own business policy (how many days counts as "soon"),
    not something this route decides — matches `GET /usage/platform/
    history`'s own caller-supplied-window shape.

    Scoped to ACTIVE/TRIAL only: PAST_DUE subscriptions are already in a
    materially different state (`grace_until`, past their renewal date) —
    a distinct future notification condition, not "expiring soon."
    """
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(days=within_days)
    items = await SubscriptionRepository(db).list_expiring_within(
        start=now, end=window_end, statuses=_EXPIRING_SOON_STATUSES
    )
    data = [InternalSubscriptionResponse.model_validate(item).model_dump(mode="json") for item in items]
    return success_response(data=data)
