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
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_usage_query_service
from app.services.usage_query_service import UsageQueryService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/usage/platform")
async def get_platform_usage(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    metrics = await service.get_platform_summary()
    return success_response(data=[m.model_dump(mode="json") for m in metrics])


@router.get("/usage/{user_id}")
async def get_user_usage(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    metrics = await service.get_summary(user_id)
    return success_response(data=[m.model_dump(mode="json") for m in metrics])
