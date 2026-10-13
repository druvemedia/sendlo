"""`/auth/*` routes. Thin: validate input via Pydantic, delegate to
`AuthService`, wrap the result in the standard response envelope. All rules
(brute-force limits, token rotation, event publishing) live in the service.
"""

import uuid

from fastapi import APIRouter, Depends, File, Request, UploadFile, status

from app.api.deps import (
    get_auth_service,
    get_current_session_id,
    get_current_token,
    get_current_user_id,
    require_apple_sign_in_enabled,
)
from app.core.config import get_settings
from app.core.redis import redis_client
from app.schemas.auth import (
    AppleCallbackRequest,
    AppleLinkRequest,
    ChangeEmailStartRequest,
    ChangePasswordRequest,
    ChangePhoneStartRequest,
    ForgotPasswordRequest,
    GoogleCallbackRequest,
    LoginHistoryEntryResponse,
    LoginRequest,
    ProfileUpdateRequest,
    RefreshRequest,
    RegisterAddIdentifierRequest,
    RegisterResendOtpRequest,
    RegisterSetPasswordRequest,
    RegisterStartRequest,
    RegisterVerifyOtpRequest,
    RegistrationStepResponse,
    ResetPasswordRequest,
    SessionResponse,
    TokenResponse,
    UserResponse,
    VerifyCodeRequest,
)
from app.services.auth_service import AuthService
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.redis import build_rate_limit_dependency
from sendlo_shared.responses import success_response
from sendlo_shared.security import TokenPayload

settings = get_settings()
router = APIRouter()

# Redis-backed, per-IP rate limits — a coarser, IP-scoped complement to
# AuthService's/OtpService's own per-identifier limits (independent layers).
register_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="auth-register"
)
login_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="auth-login"
)
otp_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="auth-otp"
)
# Avatar uploads are the one endpoint here that downloads/decodes/re-encodes
# a file server-side — a coarser cap than the others, cheap insurance
# against storage-cost/CPU abuse.
avatar_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=3600, scope="auth-avatar"
)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# ------------------------------------------------------------------
# Registration (OTP-first, dual-identifier)
# ------------------------------------------------------------------
@router.post(
    "/register/start",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(register_rate_limit)],
)
async def register_start(
    payload: RegisterStartRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Begin registration with exactly one of email or phone. No account
    exists yet — this only starts an OTP-verified Redis-backed session."""
    registration_id = await auth_service.register_start(
        name=payload.name, email=payload.email, phone=payload.phone, ip_address=_client_ip(request)
    )
    return success_response(
        message="Verification code sent",
        data=RegistrationStepResponse(registration_id=registration_id, next_step="verify_otp").model_dump(),
    )


@router.post("/register/resend-otp", dependencies=[Depends(otp_rate_limit)])
async def register_resend_otp(
    payload: RegisterResendOtpRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.register_resend_otp(
        registration_id=payload.registration_id, channel=payload.channel, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent")


@router.post("/register/verify-otp")
async def register_verify_otp(
    payload: RegisterVerifyOtpRequest, auth_service: AuthService = Depends(get_auth_service)
) -> dict:
    next_step = await auth_service.register_verify_otp(
        registration_id=payload.registration_id, channel=payload.channel, code=payload.code
    )
    return success_response(
        message="Verified",
        data=RegistrationStepResponse(registration_id=payload.registration_id, next_step=next_step).model_dump(),
    )


@router.post("/register/add-identifier", dependencies=[Depends(otp_rate_limit)])
async def register_add_identifier(
    payload: RegisterAddIdentifierRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.register_add_identifier(
        registration_id=payload.registration_id,
        email=payload.email,
        phone=payload.phone,
        ip_address=_client_ip(request),
    )
    return success_response(message="Verification code sent")


@router.post("/register/set-password")
async def register_set_password(
    payload: RegisterSetPasswordRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Creates the account and immediately logs in — no separate login step."""
    tokens: TokenResponse = await auth_service.register_set_password(
        registration_id=payload.registration_id,
        password=payload.password,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Account created", data=tokens.model_dump())


# ------------------------------------------------------------------
# Login
# ------------------------------------------------------------------
@router.post("/login", dependencies=[Depends(login_rate_limit)])
async def login(
    payload: LoginRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Authenticate with an email or phone identifier and start a new session."""
    tokens: TokenResponse = await auth_service.login(
        identifier=payload.identifier,
        password=payload.password,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Login successful", data=tokens.model_dump())


@router.post("/google/callback", dependencies=[Depends(login_rate_limit)])
async def google_callback(
    payload: GoogleCallbackRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    tokens: TokenResponse = await auth_service.login_with_google(
        code=payload.code,
        redirect_uri=payload.redirect_uri,
        code_verifier=payload.code_verifier,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Login successful", data=tokens.model_dump())


@router.post("/google/unlink")
async def google_unlink(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.unlink_google(user_id=user_id)
    return success_response(message="Google account unlinked")


# ------------------------------------------------------------------
# Sign in with Apple (native iOS) — 404 unless APPLE_SIGN_IN_ENABLED
# ------------------------------------------------------------------
@router.post(
    "/apple/callback",
    dependencies=[Depends(require_apple_sign_in_enabled), Depends(login_rate_limit)],
)
async def apple_callback(
    payload: AppleCallbackRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    tokens: TokenResponse = await auth_service.login_with_apple(
        identity_token=payload.identity_token,
        authorization_code=payload.authorization_code,
        raw_nonce=payload.raw_nonce,
        given_name=payload.full_name.given_name if payload.full_name else None,
        family_name=payload.full_name.family_name if payload.full_name else None,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Login successful", data=tokens.model_dump())


@router.post(
    "/apple/link",
    dependencies=[Depends(require_apple_sign_in_enabled), Depends(login_rate_limit)],
)
async def apple_link(
    payload: AppleLinkRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.link_apple(
        user_id=user_id,
        session_id=current_session_id,
        identity_token=payload.identity_token,
        authorization_code=payload.authorization_code,
        raw_nonce=payload.raw_nonce,
        current_password=payload.current_password,
    )
    return success_response(message="Apple ID linked")


@router.post("/apple/unlink", dependencies=[Depends(require_apple_sign_in_enabled)])
async def apple_unlink(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.unlink_apple(user_id=user_id)
    return success_response(message="Apple ID unlinked")


# ------------------------------------------------------------------
# Password reset / change
# ------------------------------------------------------------------
@router.post("/password/forgot", dependencies=[Depends(otp_rate_limit)])
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.forgot_password(identifier=payload.identifier, ip_address=_client_ip(request))
    return success_response(message="If an account exists, a verification code was sent")


@router.post("/password/reset")
async def reset_password(
    payload: ResetPasswordRequest, auth_service: AuthService = Depends(get_auth_service)
) -> dict:
    await auth_service.reset_password(
        identifier=payload.identifier, code=payload.code, new_password=payload.new_password
    )
    return success_response(message="Password reset. All devices have been logged out")


@router.post("/password/change")
async def change_password(
    payload: ChangePasswordRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_password(
        user_id=user_id,
        current_password=payload.current_password,
        new_password=payload.new_password,
        current_session_id=current_session_id,
    )
    return success_response(message="Password changed. Other devices have been logged out")


# ------------------------------------------------------------------
# Email / phone change (authenticated, OTP-gated)
# ------------------------------------------------------------------
@router.post("/email/change/start", dependencies=[Depends(otp_rate_limit)])
async def change_email_start(
    payload: ChangeEmailStartRequest,
    request: Request,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_email_start(
        user_id=user_id, new_email=payload.new_email, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent to new email")


@router.post("/email/change/verify")
async def change_email_verify(
    payload: VerifyCodeRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_email_verify(user_id=user_id, code=payload.code)
    return success_response(message="Email updated")


@router.post("/phone/change/start", dependencies=[Depends(otp_rate_limit)])
async def change_phone_start(
    payload: ChangePhoneStartRequest,
    request: Request,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_phone_start(
        user_id=user_id, new_phone=payload.new_phone, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent to new phone number")


@router.post("/phone/change/verify")
async def change_phone_verify(
    payload: VerifyCodeRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_phone_verify(user_id=user_id, code=payload.code)
    return success_response(message="Phone number updated")


# ------------------------------------------------------------------
# Sessions / login history
# ------------------------------------------------------------------
@router.get("/sessions")
async def list_sessions(
    user_id: uuid.UUID = Depends(get_current_user_id),
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    sessions = await auth_service.list_sessions(user_id=user_id)
    data = [
        SessionResponse(
            id=s.id,
            device_name=s.device_name,
            browser=s.browser,
            os=s.os,
            login_method=s.login_method,
            created_at=s.created_at,
            last_seen_at=s.last_seen_at,
            is_current=s.id == current_session_id,
        ).model_dump()
        for s in sessions
    ]
    return success_response(data=data)


@router.post("/sessions/revoke-all")
async def revoke_all_sessions(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.revoke_all_sessions(user_id=user_id)
    return success_response(message="All devices have been logged out")


@router.get("/login-history")
async def login_history(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    entries = await auth_service.login_history(user_id=user_id)
    data = [LoginHistoryEntryResponse(**entry).model_dump() for entry in entries]
    return success_response(data=data)


# ------------------------------------------------------------------
# Refresh / logout / profile (unchanged from Milestone 2/3)
# ------------------------------------------------------------------
@router.post("/refresh")
async def refresh(
    payload: RefreshRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Rotate a refresh token for a new access/refresh token pair."""
    tokens: TokenResponse = await auth_service.refresh(
        raw_refresh_token=payload.refresh_token, ip_address=_client_ip(request)
    )
    return success_response(message="Token refreshed", data=tokens.model_dump())


@router.post("/logout")
async def logout(
    token: TokenPayload = Depends(get_current_token),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Revoke the current session only — other devices stay logged in."""
    if token.sid is not None:
        await auth_service.logout(session_id=uuid.UUID(token.sid))
    return success_response(message="Logged out")


@router.get("/me")
async def me(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Return the authenticated user's profile."""
    user = await auth_service.get_current_user(user_id=user_id)
    return success_response(data=await _user_view(auth_service, user))


# ------------------------------------------------------------------
# Profile Management (name + avatar)
# ------------------------------------------------------------------
async def _user_view(auth_service: AuthService, user) -> dict:
    """`UserResponse` for the caller's own account, including the
    identity-table-backed `apple_linked` flag."""
    apple_linked = await auth_service.is_apple_linked(user_id=user.id)
    return UserResponse.from_user(user, apple_linked=apple_linked).model_dump(mode="json")


async def _read_capped(file: UploadFile, *, max_bytes: int) -> bytes:
    """Streams the upload in chunks so an oversized/lying-about-its-size
    file is rejected before it's fully buffered in memory — same reasoning
    as `AvatarService.fetch_google_picture`'s streaming cap.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValidationException("Image exceeds the size limit")
        chunks.append(chunk)
    return b"".join(chunks)


@router.patch("/me")
async def update_profile(
    payload: ProfileUpdateRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    user = await auth_service.update_profile_name(user_id=user_id, name=payload.name)
    return success_response(message="Profile updated", data=await _user_view(auth_service, user))


@router.post("/me/avatar", dependencies=[Depends(avatar_rate_limit)])
async def upload_avatar(
    file: UploadFile = File(...),
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    raw_bytes = await _read_capped(file, max_bytes=settings.avatar_max_bytes)
    user = await auth_service.upload_avatar(user_id=user_id, raw_bytes=raw_bytes)
    return success_response(message="Avatar updated", data=await _user_view(auth_service, user))


@router.delete("/me/avatar")
async def delete_avatar(
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    user = await auth_service.remove_avatar(user_id=user_id)
    return success_response(message="Avatar removed", data=await _user_view(auth_service, user))
