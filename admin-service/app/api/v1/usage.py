"""`/api/v1/admin/usage/*` — proxies to usage-service's
`/api/v1/internal/usage/*` (Usage & Limits Tracking, Phase 10). Read-only,
gated by `usage.read` — same "listing/reading is unrestricted read access"
posture as `subscriptions.py`'s `list_subscriptions`, no audit-wrap service
needed (nothing here mutates anything, matching the codebase-wide
convention that only writes go through an `*_admin_service` audit layer).
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_usage_service_client, require_permission
from app.clients.usage_service_client import UsageServiceClient
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/usage")


@router.get("/platform")
async def get_platform_usage(
    admin_id=Depends(require_permission("usage.read")),
    client: UsageServiceClient = Depends(get_usage_service_client),
) -> dict:
    result = await client.get_platform_usage(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))
    return success_response(data=result.get("data"))


@router.get("/{user_id}")
async def get_user_usage(
    user_id: str,
    admin_id=Depends(require_permission("usage.read")),
    client: UsageServiceClient = Depends(get_usage_service_client),
) -> dict:
    result = await client.get_user_usage(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id)
    return success_response(data=result.get("data"))
