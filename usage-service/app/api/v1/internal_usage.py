"""`/internal/usage/*` — admin-scoped, consumed exclusively by admin-service
(Usage & Limits Tracking, Phase 10). Gated by the shared
`ADMIN_SERVICE_CREDENTIAL`, not a creator JWT — see
`sendlo_shared.security.service_credential`'s docstring. Nginx grants this
NO public location block, same as payment-service's `/api/v1/internal/*`.

`/usage/{user_id}` reuses `UsageQueryService.get_summary` exactly - the
same per-metric shape a creator's own `GET /usage` returns, just for a
user_id an admin supplies instead of one resolved from a JWT. `/usage/platform`
is the one query this service has that no creator-facing route exposes -
aggregate consumption across every user, not any one user's limit.

`/usage/platform/history` (Super Admin Control Plane project, Part J3/J4)
extends this with a date-range daily trend, sourced directly from the
durable `usage_ledger` at request time — see
`UsageQueryService.get_platform_history`.
"""

import uuid
from datetime import date as date_type

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_admin_purge_service, get_admin_service_caller, get_service_caller, get_usage_query_service
from app.services.admin_purge_service import AdminPurgeService
from app.services.usage_query_service import UsageQueryService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.period import DateRange, InvalidPeriodError, resolve_period
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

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


@router.get("/usage/platform")
async def get_platform_usage(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    metrics = await service.get_platform_summary()
    return success_response(data=[m.model_dump(mode="json") for m in metrics])


@router.get("/usage/platform/history")
async def get_platform_usage_history(
    date_range: DateRange = Depends(get_date_range),
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    points = await service.get_platform_history(date_from=date_range.date_from, date_to=date_range.date_to)
    return success_response(data=[p.model_dump(mode="json") for p in points])


@router.get("/usage/threshold-check")
async def get_usage_threshold_hits(
    threshold_percent: float = Query(default=80.0, ge=1.0, le=1000.0),
    caller=Depends(get_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    """Notification Platform project, Gate 6 — called directly by
    notification-service's scheduled poller (`get_service_caller`, NOT
    `get_admin_service_caller`: an unattended peer-service read, not an
    admin action). `threshold_percent` is the CALLER's own business
    policy, matching `expiring-soon`'s `within_days` shape in
    payment-service. Registered before `/usage/{user_id}` so it is never
    shadowed by that path-parameter route."""
    hits = await service.list_users_over_threshold(threshold_percent=threshold_percent)
    return success_response(data=[h.model_dump(mode="json") for h in hits])


@router.get("/usage/{user_id}")
async def get_user_usage(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    metrics = await service.get_summary(user_id)
    return success_response(data=[m.model_dump(mode="json") for m in metrics])


@router.delete("/users/{user_id}/purge")
async def purge_user_usage(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """Sendlo V1.1.3: one step of admin-service's account-deletion saga
    (`app/services/admin_purge_service.py`). Admin-service credential only;
    idempotent; never called directly by a human."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Usage data purged")
