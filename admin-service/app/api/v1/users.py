"""`/api/v1/admin/users/*` — read-only, proxies to auth-service's
`/api/v1/internal/users` (see `auth-service/app/api/v1/internal_users.py`).
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_auth_service_client, require_permission
from app.clients.auth_service_client import AuthServiceClient
from app.core.config import get_settings
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/users")
settings = get_settings()

_PERMISSION = "users.read"


@router.get("")
async def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    search: str | None = Query(default=None),
    admin_id=Depends(require_permission(_PERMISSION)),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> dict:
    result = await client.list_users(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, search=search
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/{user_id}")
async def get_user(
    user_id: str,
    admin_id=Depends(require_permission(_PERMISSION)),
    client: AuthServiceClient = Depends(get_auth_service_client),
) -> dict:
    result = await client.get_user(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id)
    return success_response(data=result.get("data"))
