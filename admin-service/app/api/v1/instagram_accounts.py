"""`/api/v1/admin/instagram-accounts/*` — proxies to instagram-service's
`/api/v1/internal/instagram-accounts/*` (Super Admin Control Plane project
— closes the confirmed MISSING gap: instagram-service had zero
admin-service integration before this project). Read-only, gated by
`instagram.read`. Never returns an access token — see
`instagram-service/app/schemas/internal_admin.py`'s docstring; this proxy
layer just forwards whatever that response already omits.
"""

import uuid

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_instagram_service_client, require_permission
from app.clients.instagram_service_client import InstagramServiceClient
from app.core.config import get_settings
from sendlo_shared.responses import ResponseMetadata, success_response

router = APIRouter(prefix="/instagram-accounts")
settings = get_settings()


@router.get("/summary")
async def get_instagram_accounts_summary(
    admin_id=Depends(require_permission("instagram.read")),
    client: InstagramServiceClient = Depends(get_instagram_service_client),
) -> dict:
    result = await client.get_summary(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))
    return success_response(data=result.get("data"))


@router.get("")
async def list_instagram_accounts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=settings.default_page_size, ge=1, le=settings.max_page_size),
    connected: bool | None = Query(default=None),
    admin_id=Depends(require_permission("instagram.read")),
    client: InstagramServiceClient = Depends(get_instagram_service_client),
) -> dict:
    result = await client.list_accounts(
        admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, connected=connected
    )
    metadata = result.get("metadata")
    return success_response(
        data=result.get("data"), metadata=ResponseMetadata(**metadata) if metadata else None
    )


@router.get("/{account_id}")
async def get_instagram_account(
    account_id: str,
    admin_id=Depends(require_permission("instagram.read")),
    client: InstagramServiceClient = Depends(get_instagram_service_client),
) -> dict:
    result = await client.get_account(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), account_id=account_id)
    return success_response(data=result.get("data"))
