"""`/api/v1/admin/roles` — read-only catalog of roles and permission codes,
for populating the Admin Panel's role-assignment UI."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.repositories.rbac_repository import RbacRepository
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/roles")


@router.get("")
async def list_roles(
    _admin_id=Depends(require_permission("roles.manage")),
    db: AsyncSession = Depends(get_db),
) -> dict:
    repo = RbacRepository(db)
    roles = await repo.list_roles()
    permissions = await repo.list_permissions()
    data = {
        "roles": [{"id": str(r.id), "name": r.name, "description": r.description} for r in roles],
        "permissions": [{"id": str(p.id), "code": p.code, "description": p.description} for p in permissions],
    }
    return success_response(data=data)
