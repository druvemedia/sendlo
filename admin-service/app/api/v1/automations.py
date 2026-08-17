"""`/api/v1/admin/automations/*` — proxies to automation-service's
`/api/v1/internal/automations/*` (Super Admin Control Plane project —
closes the confirmed MISSING gap: automation-service had zero admin-service
integration before this project). Read-only, gated by `automations.read` —
same "listing/reading is unrestricted read access, no audit-wrap service
needed" posture as `usage.py`/`payments.py`. Per the approved plan
(Part B §10 / Part H §H9), admin mutation of customer automations/workflows
is explicitly out of scope for this pass — visibility only.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_automation_service_client, require_permission
from app.clients.automation_service_client import AutomationServiceClient
from app.core.config import get_settings
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/automations")
settings = get_settings()


@router.get("/summary")
async def get_automations_summary(
    admin_id=Depends(require_permission("automations.read")),
    client: AutomationServiceClient = Depends(get_automation_service_client),
) -> dict:
    result = await client.get_summary(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))
    return success_response(data=result.get("data"))


@router.get("")
async def list_automations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    enabled: bool | None = Query(default=None),
    admin_id=Depends(require_permission("automations.read")),
    client: AutomationServiceClient = Depends(get_automation_service_client),
) -> dict:
    result = await client.list_automations(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, enabled=enabled
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/{automation_id}")
async def get_automation(
    automation_id: str,
    admin_id=Depends(require_permission("automations.read")),
    client: AutomationServiceClient = Depends(get_automation_service_client),
) -> dict:
    result = await client.get_automation(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), automation_id=automation_id
    )
    return success_response(data=result.get("data"))
