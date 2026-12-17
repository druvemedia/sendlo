"""`/api/v1/admin/auth/*` — Super Admin bootstrap, sign-in by SMS code,
enrolment of a mobile number, session refresh, logout, and `me`. The old
password routes are in `retired_password_auth.py`: they answer 410.

No permission check on any of these routes: bootstrap, sign-in and enrolment
happen before an admin has a session at all, `refresh`/`logout` are authenticated
by the token/session itself (not RBAC — logging out never requires a
permission), and `me` only ever returns the caller's own identity/
permissions (never anyone else's — no `admin_id` path param exists here
for that reason).
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    bootstrap_rate_limit,
    get_admin_auth_service,
    get_admin_sign_in_service,
    get_current_admin_id,
    get_current_admin_session_id,
    get_db,
    otp_request_rate_limit,
    otp_verify_rate_limit,
    refresh_rate_limit,
)
from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from app.schemas.admin_auth import (
    AdminUserResponse,
    BootstrapRequest,
    EnrollPhoneRequest,
    EnrollPhoneVerifyRequest,
    EnrollRequest,
    EnrollVerifyRequest,
    MeResponse,
    RefreshRequest,
    RefreshResponse,
    SignInCodeRequest,
    SignInVerifyRequest,
    TokenResponse,
)
from app.services.admin_auth_service import AdminAuthService, TokenPair
from app.services.admin_sign_in_service import AdminSignInService
from app.services.rbac_service import RbacService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/auth")


async def _to_response(admin_user: AdminUser, db: AsyncSession) -> AdminUserResponse:
    roles = await RbacService(RbacRepository(db)).get_role_names(admin_user.id)
    return AdminUserResponse(
        id=str(admin_user.id), email=admin_user.email, name=admin_user.name,
        is_active=admin_user.is_active, phone_enrolled=admin_user.phone_verified_at is not None, roles=roles,
    )


async def _signed_in(admin_user: AdminUser, tokens: TokenPair, db: AsyncSession) -> dict:
    response = TokenResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
        admin=await _to_response(admin_user, db),
    )
    return success_response(data=response.model_dump())


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post("/bootstrap", dependencies=[Depends(bootstrap_rate_limit)])
async def bootstrap(
    payload: BootstrapRequest,
    db: AsyncSession = Depends(get_db),
    service: AdminAuthService = Depends(get_admin_auth_service),
) -> dict:
    admin_user = await service.bootstrap_super_admin(presented_secret=payload.secret, name=payload.name)
    return success_response(data=(await _to_response(admin_user, db)).model_dump(), message="Super Admin created")


@router.post("/otp/request", dependencies=[Depends(otp_request_rate_limit)])
async def request_sign_in_code(
    payload: SignInCodeRequest,
    request: Request,
    service: AdminSignInService = Depends(get_admin_sign_in_service),
) -> dict:
    await service.request_code(phone=payload.phone, ip_address=_client_ip(request))
    return success_response(message="If this number belongs to an admin, a verification code was sent")


@router.post("/otp/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def verify_sign_in_code(
    payload: SignInVerifyRequest,
    db: AsyncSession = Depends(get_db),
    service: AdminSignInService = Depends(get_admin_sign_in_service),
) -> dict:
    admin_user, tokens = await service.verify_code(phone=payload.phone, code=payload.code)
    return await _signed_in(admin_user, tokens, db)


# Enrolment: only for an admin with no verified number (new, created before
# passwords were removed, or reset by a Super Admin).
@router.post("/enroll/request", dependencies=[Depends(otp_request_rate_limit)])
async def enroll_request(
    payload: EnrollRequest,
    request: Request,
    service: AdminSignInService = Depends(get_admin_sign_in_service),
) -> dict:
    await service.enroll_request(email=payload.email, ip_address=_client_ip(request))
    return success_response(message="If this admin still has to set up a number, a verification code was sent")


@router.post("/enroll/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def enroll_verify(
    payload: EnrollVerifyRequest, service: AdminSignInService = Depends(get_admin_sign_in_service)
) -> dict:
    token = await service.enroll_verify(email=payload.email, code=payload.code)
    return success_response(data={"enrollment_token": token})


@router.post("/enroll/phone/request", dependencies=[Depends(otp_request_rate_limit)])
async def enroll_phone_request(
    payload: EnrollPhoneRequest,
    request: Request,
    service: AdminSignInService = Depends(get_admin_sign_in_service),
) -> dict:
    await service.enroll_phone_request(
        enrollment_token=payload.enrollment_token, phone=payload.phone, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent")


@router.post("/enroll/phone/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def enroll_phone_verify(
    payload: EnrollPhoneVerifyRequest,
    db: AsyncSession = Depends(get_db),
    service: AdminSignInService = Depends(get_admin_sign_in_service),
) -> dict:
    admin_user, tokens = await service.enroll_phone_verify(
        enrollment_token=payload.enrollment_token, code=payload.code
    )
    return await _signed_in(admin_user, tokens, db)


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
