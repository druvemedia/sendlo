"""`/auth/*` routes. Thin: validate input via Pydantic, delegate to
`AuthService`, wrap the result in the standard response envelope. All rules
(step-up, token rotation, event publishing) live in the service.

The old password endpoints are in `retired_password_auth.py`: they answer 410.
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
    ChangePhoneStartRequest,
    GoogleCallbackRequest,
    LoginHistoryEntryResponse,
    LoginOtpRequest,
    LoginOtpVerifyRequest,
    ProfileUpdateRequest,
    RecoveryPhoneRequest,
    RecoveryPhoneVerifyRequest,
    RecoveryRequest,
    RecoveryVerifyRequest,
    RefreshRequest,
    RegisterAddIdentifierRequest,
    RegisterCompleteRequest,
    RegisterResendOtpRequest,
    RegisterStartRequest,
    RegisterVerifyOtpRequest,
    RegistrationStepResponse,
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
# OtpService's own per-identifier limits (independent layers).
register_rate_limit = build_rate_limit_dependency(
    redis_client, limit=5, window_seconds=60, scope="auth-register"
)
login_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="auth-login"
)
otp_rate_limit = build_rate_limit_dependency(
    redis_client, limit=10, window_seconds=60, scope="auth-otp"
)
# Every route that checks a code, so one client cannot spread guesses across
# many numbers. Guesses at a single code are limited by OtpService itself.
otp_verify_rate_limit = build_rate_limit_dependency(
    redis_client, limit=30, window_seconds=60, scope="auth-otp-verify"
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
# Registration, mobile number first, then email (released clients)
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
    """Send a code to the mobile number. No account exists yet — this only
    starts an OTP-verified Redis-backed session."""
    registration_id = await auth_service.register_start(
        name=payload.name, phone=payload.phone, ip_address=_client_ip(request)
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


@router.post("/register/verify-otp", dependencies=[Depends(otp_verify_rate_limit)])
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
        registration_id=payload.registration_id, email=payload.email, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent")


@router.post("/register/complete", dependencies=[Depends(register_rate_limit)])
async def register_complete(
    payload: RegisterCompleteRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Creates the account and immediately signs in. Both the mobile number
    and the email must have been verified on this registration."""
    tokens: TokenResponse = await auth_service.register_complete(
        registration_id=payload.registration_id,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Account created", data=tokens.model_dump())


# ------------------------------------------------------------------
# Unified sign-in with a mobile number: new and existing accounts
# ------------------------------------------------------------------
@router.post("/phone/start", dependencies=[Depends(otp_rate_limit)])
async def phone_start(
    payload: LoginOtpRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Text a code to any valid number. Says nothing about whether the number
    has an account."""
    await auth_service.phone_start(phone=payload.phone, ip_address=_client_ip(request))
    return success_response(message="Verification code sent")


@router.post("/phone/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def phone_verify(
    payload: LoginOtpVerifyRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Signs in the account with this number, or creates one. A new account
    has `onboarding_required: true` in `/auth/me`."""
    tokens: TokenResponse = await auth_service.phone_verify(
        phone=payload.phone,
        code=payload.code,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Login successful", data=tokens.model_dump())


# ------------------------------------------------------------------
# Sign-in, existing accounts only (released clients)
# ------------------------------------------------------------------
@router.post("/login/otp/request", dependencies=[Depends(otp_rate_limit)])
async def login_request_otp(
    payload: LoginOtpRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Text a sign-in code. The response never says whether the number has an
    account."""
    await auth_service.login_request_otp(phone=payload.phone, ip_address=_client_ip(request))
    return success_response(message="If this number has a Sendlo account, a verification code is being sent")


@router.post("/login/otp/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def login_verify_otp(
    payload: LoginOtpVerifyRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    tokens: TokenResponse = await auth_service.login_verify_otp(
        phone=payload.phone,
        code=payload.code,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Login successful", data=tokens.model_dump())


# ------------------------------------------------------------------
# Account recovery — no access to the sign-in number, or none on the account
# ------------------------------------------------------------------
@router.post("/recovery/request", dependencies=[Depends(otp_rate_limit)])
async def recovery_request(
    payload: RecoveryRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.recovery_request(email=payload.email, ip_address=_client_ip(request))
    return success_response(message="If an account exists, a verification code is being sent")


@router.post("/recovery/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def recovery_verify(
    payload: RecoveryVerifyRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    token = await auth_service.recovery_verify(
        email=payload.email, code=payload.code, ip_address=_client_ip(request)
    )
    return success_response(
        message="Verified", data={"recovery_token": token, "expires_in": settings.recovery_session_ttl_seconds}
    )


@router.post("/recovery/phone/request", dependencies=[Depends(otp_rate_limit)])
async def recovery_phone_request(
    payload: RecoveryPhoneRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.recovery_phone_request(
        recovery_token=payload.recovery_token, phone=payload.phone, ip_address=_client_ip(request)
    )
    return success_response(message="Verification code sent")


@router.post("/recovery/phone/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def recovery_phone_verify(
    payload: RecoveryPhoneVerifyRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Sets the verified number as the sign-in number, signs out every other
    device and signs in."""
    tokens: TokenResponse = await auth_service.recovery_phone_verify(
        recovery_token=payload.recovery_token,
        code=payload.code,
        ip_address=_client_ip(request),
        device_id=payload.device_id,
        device_name=payload.device_name,
        user_agent=request.headers.get("user-agent"),
    )
    return success_response(message="Account recovered", data=tokens.model_dump())


# ------------------------------------------------------------------
# Step-up — confirm a sensitive action while signed in
# ------------------------------------------------------------------
@router.post("/step-up/request", dependencies=[Depends(otp_rate_limit)])
async def step_up_request(
    request: Request,
    user_id: uuid.UUID = Depends(get_current_user_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    """Send a code to the account's verified number (or email, if it has no
    verified number) for use as `otp_code` on a sensitive route."""
    target = await auth_service.step_up_request(user_id=user_id, ip_address=_client_ip(request))
    return success_response(message="Verification code sent", data=target)


# ------------------------------------------------------------------
# Google
# ------------------------------------------------------------------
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
        otp_code=payload.otp_code,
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
# Email / phone change (authenticated, step-up + OTP-gated)
# ------------------------------------------------------------------
@router.post("/email/change/start", dependencies=[Depends(otp_rate_limit)])
async def change_email_start(
    payload: ChangeEmailStartRequest,
    request: Request,
    user_id: uuid.UUID = Depends(get_current_user_id),
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_email_start(
        user_id=user_id, session_id=current_session_id, new_email=payload.new_email,
        otp_code=payload.otp_code, ip_address=_client_ip(request),
    )
    return success_response(message="Verification code sent to new email")


@router.post("/email/change/verify", dependencies=[Depends(otp_verify_rate_limit)])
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
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_phone_start(
        user_id=user_id, session_id=current_session_id, new_phone=payload.new_phone,
        otp_code=payload.otp_code, ip_address=_client_ip(request),
    )
    return success_response(message="Verification code sent to new phone number")


@router.post("/phone/change/verify", dependencies=[Depends(otp_verify_rate_limit)])
async def change_phone_verify(
    payload: VerifyCodeRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    current_session_id: uuid.UUID = Depends(get_current_session_id),
    auth_service: AuthService = Depends(get_auth_service),
) -> dict:
    await auth_service.change_phone_verify(user_id=user_id, session_id=current_session_id, code=payload.code)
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
        raw_refresh_token=payload.refresh_token,
        operation_id=payload.operation_id,
        ip_address=_client_ip(request),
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
