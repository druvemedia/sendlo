"""`/usage/*` — creator-facing, JWT-authenticated. `GET /usage` returns
every usage-type metric's state for the caller's own current period;
`GET /usage/{metric}` returns just one. Both read the durable ledger, never
the Redis gate's own counters (see `UsageQueryService`'s module docstring
for why that's the correct read source, not a shortcut).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_usage_query_service
from app.services.usage_query_service import UsageQueryService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.get("")
async def get_usage_summary(
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    metrics = await service.get_summary(user_id)
    return success_response(data=[m.model_dump(mode="json") for m in metrics])


@router.get("/{metric}")
async def get_usage_metric(
    metric: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: UsageQueryService = Depends(get_usage_query_service),
) -> dict:
    result = await service.get_metric(user_id, metric)
    return success_response(data=result.model_dump(mode="json"))
