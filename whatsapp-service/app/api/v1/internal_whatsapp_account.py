"""`/api/v1/internal/users/{user_id}/purge` — admin-scoped, called
exclusively by admin-service's cross-service user hard-delete saga (Super
Admin Control Plane project), gated by the shared `ADMIN_SERVICE_CREDENTIAL`
(`get_admin_service_caller`), not a creator JWT. Mirrors instagram-service's
`/api/v1/internal/instagram-accounts`'s purge route exactly — see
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
async def purge_user_whatsapp_data(
    user_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AdminPurgeService = Depends(get_admin_purge_service),
) -> dict:
    """One step of admin-service's cross-service user hard-delete saga —
    see `app/services/admin_purge_service.py`. Never called directly by a
    human; no reason/confirmation parameter of its own, since that
    confirmation already happened once at the saga's entry point in
    admin-service."""
    result = await service.purge_user(user_id)
    return success_response(data=result, message="WhatsApp data purged")
