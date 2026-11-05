"""`/api/v1/internal/users/{user_id}/purge` — Sendlo V1.1.3 account-deletion
saga step for analytics-service. Gated by the shared
`ADMIN_SERVICE_CREDENTIAL` (`get_admin_service_caller`), never a creator
JWT; not exposed by nginx (no `/api/v1/internal` location). See
`app/services/admin_purge_service.py`.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_purge_service, get_admin_service_caller
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.delete("/users/{user_id}/purge")
async def purge_user_analytics(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Analytics data purged")
