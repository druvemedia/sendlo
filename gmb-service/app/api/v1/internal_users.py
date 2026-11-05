"""`DELETE /api/v1/internal/users/{user_id}/purge` — account-deletion saga
step for gmb-service. Under product decision D6 (2026-11-06) it removes the
deleted account's ACCESS (Google grant revoked, credentials destroyed,
Google identity detached, future automation stopped) and RETAINS the
historical business data; it deletes only transient OAuth state. The route
path is kept from V1.1.3 for wiring stability. Admin-service credential
only; no nginx location for `/api/v1/internal/*`. See
`app/services/admin_purge_service.py`.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_purge_service, get_admin_service_caller
from app.services.admin_purge_service import AdminPurgeService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.delete("/internal/users/{user_id}/purge")
async def purge_user_gmb_data(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    result = await service.purge_user(user_id)
    return success_response(data=result, message="Google access revoked; GMB history retained (D6)")
