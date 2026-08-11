"""`/api/v1/internal/users` — admin-scoped, read-only user listing.

Consumed exclusively by admin-service (Admin Panel Phase 0 audit, Section
Q's MVP). Authenticated with `get_admin_service_caller` (the shared
`ADMIN_SERVICE_CREDENTIAL`), NOT the creator JWT dependency every other
route in this service uses — a creator's access token is not accepted
here, and this service credential is not accepted on any creator-facing
route. Not registered in `infra/nginx/conf.d/sendlo.conf`'s public
ingress — reachable only from inside the Docker network, same trust
boundary as `analytics-service`'s `/platform-analytics/*`, with this
service-credential check as the second, independent layer (see
`sendlo_shared.security.service_credential`'s docstring for why network
position alone was rejected for this).
"""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin_service_caller
from app.db.session import get_db
from app.repositories.user_repository import UserRepository
from app.schemas.auth import UserResponse
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import ResponseMetadata, success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/users")
async def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    search: str | None = Query(default=None),
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    items, total = await UserRepository(db).list_page(
        offset=(page - 1) * page_size, limit=page_size, search=search
    )
    data = [UserResponse.from_user(item).model_dump(mode="json") for item in items]
    return success_response(data=data, metadata=ResponseMetadata(page=page, page_size=page_size, total=total))


@router.get("/users/{user_id}")
async def get_user(
    user_id: uuid.UUID,
    _caller: AdminServiceCaller = Depends(get_admin_service_caller),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = await UserRepository(db).get_by_id(user_id, include_deleted=True)
    if user is None:
        raise NotFoundException("User not found")
    return success_response(data=UserResponse.from_user(user).model_dump(mode="json"))
