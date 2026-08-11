"""`/api/v1/admin/auth/*` — Super Admin bootstrap, admin login, session
refresh, logout, and `me`.

No permission check on any of these routes: `bootstrap`/`login` happen
before an admin has a session at all, `refresh`/`logout` are authenticated
by the token/session itself (not RBAC — logging out never requires a
permission), and `me` only ever returns the caller's own identity/
permissions (never anyone else's — no `admin_id` path param exists here
for that reason).
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    bootstrap_rate_limit,
    get_admin_auth_service,
    get_current_admin_id,
    get_current_admin_session_id,
    get_db,
    get_password_reset_service,
    login_rate_limit,
    password_reset_rate_limit,
    refresh_rate_limit,
)
from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from app.schemas.admin_auth import (
    AdminUserResponse,
    BootstrapRequest,
    LoginRequest,
    MeResponse,
    RefreshRequest,
    RefreshResponse,
    TokenResponse,
)
from app.schemas.password_reset import ConfirmResetRequest, RequestResetRequest
from app.services.admin_auth_service import AdminAuthService
from app.services.password_reset_service import PasswordResetService
from app.services.rbac_service import RbacService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/auth")


async def _to_response(admin_user: AdminUser, db: AsyncSession) -> AdminUserResponse:
    roles = await RbacService(RbacRepository(db)).get_role_names(admin_user.id)
    return AdminUserResponse(
        id=str(admin_user.id), email=admin_user.email, name=admin_user.name,
        is_active=admin_user.is_active, password_reset_required=admin_user.password_reset_required, roles=roles,
    )


@router.post("/bootstrap", dependencies=[Depends(bootstrap_rate_limit)])
async def bootstrap(
    payload: BootstrapRequest,
    db: AsyncSession = Depends(get_db),
    service: AdminAuthService = Depends(get_admin_auth_service),
) -> dict:
    admin_user = await service.bootstrap_super_admin(
        presented_secret=payload.secret, name=payload.name, password=payload.password
    )
    return success_response(data=(await _to_response(admin_user, db)).model_dump(), message="Super Admin created")


@router.post("/login", dependencies=[Depends(login_rate_limit)])
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
    service: AdminAuthService = Depends(get_admin_auth_service),
) -> dict:
    admin_user, tokens = await service.login(email=payload.email, password=payload.password)
    response = TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
        admin=await _to_response(admin_user, db),
    )
    return success_response(data=response.model_dump())


@router.post("/refresh", dependencies=[Depends(refresh_rate_limit)])
async def refresh(
    payload: RefreshRequest,
    service: AdminAuthService = Depends(get_admin_auth_service),
) -> dict:
    tokens = await service.refresh(raw_refresh_token=payload.refresh_token)
    response = RefreshResponse(
        access_token=tokens.access_token, refresh_token=tokens.refresh_token, expires_in=tokens.expires_in
    )
    return success_response(data=response.model_dump())


@router.post("/logout")
async def logout(
    session_id=Depends(get_current_admin_session_id),
    service: AdminAuthService = Depends(get_admin_auth_service),
) -> dict:
    await service.logout(session_id=session_id)
    return success_response(message="Logged out")


@router.post("/password/forgot", dependencies=[Depends(password_reset_rate_limit)])
async def forgot_password(
    payload: RequestResetRequest,
    service: PasswordResetService = Depends(get_password_reset_service),
) -> dict:
    await service.request_reset(email=payload.email)
    return success_response(message="If an account exists, a verification code was sent")


@router.post("/password/reset", dependencies=[Depends(password_reset_rate_limit)])
async def reset_password(
    payload: ConfirmResetRequest,
    service: PasswordResetService = Depends(get_password_reset_service),
) -> dict:
    await service.confirm_reset(email=payload.email, code=payload.code, new_password=payload.new_password)
    return success_response(message="Password reset. All sessions have been logged out")


@router.get("/me")
async def me(
    admin_id=Depends(get_current_admin_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    admin_user = await AdminUserRepository(db).get_by_id(admin_id)
    if admin_user is None:
        raise NotFoundException("Admin not found")

    permissions = await RbacService(RbacRepository(db)).get_effective_permissions(admin_id)
    response = MeResponse(admin=await _to_response(admin_user, db), permissions=sorted(permissions))
    return success_response(data=response.model_dump())
