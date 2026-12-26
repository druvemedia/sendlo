"""Request/response schemas for the `/auth` endpoints.

Email / phone normalization is deliberately NOT enforced here via Pydantic
validators — it lives in `sendlo_shared.validators` so the same rules apply
wherever else an email/phone is accepted, not just at one call site.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, EmailStr, Field


_PHONE = Field(min_length=1, max_length=32)
_CODE = Field(min_length=1, max_length=16)
_DEVICE = Field(default=None, max_length=255)


class RegisterStartRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    phone: str = _PHONE


class RegisterResendOtpRequest(BaseModel):
    registration_id: str
    channel: Literal["email", "phone"]


class RegisterVerifyOtpRequest(BaseModel):
    registration_id: str
    channel: Literal["email", "phone"]
    code: str = Field(min_length=1, max_length=16)


class RegisterAddIdentifierRequest(BaseModel):
    registration_id: str
    email: EmailStr


class RegisterCompleteRequest(BaseModel):
    registration_id: str
    device_id: str | None = _DEVICE
    device_name: str | None = _DEVICE


class RegistrationStepResponse(BaseModel):
    registration_id: str
    next_step: str


class LoginOtpRequest(BaseModel):
    """Also the body of `/phone/start`."""

    phone: str = _PHONE


class LoginOtpVerifyRequest(BaseModel):
    """Also the body of `/phone/verify`."""

    phone: str = _PHONE
    code: str = _CODE
    device_id: str | None = _DEVICE
    device_name: str | None = _DEVICE


class RecoveryRequest(BaseModel):
    email: EmailStr


class RecoveryVerifyRequest(BaseModel):
    email: EmailStr
    code: str = _CODE


class RecoveryPhoneRequest(BaseModel):
    recovery_token: str = Field(min_length=1, max_length=128)
    phone: str = _PHONE


class RecoveryPhoneVerifyRequest(BaseModel):
    recovery_token: str = Field(min_length=1, max_length=128)
    code: str = _CODE
    device_id: str | None = _DEVICE
    device_name: str | None = _DEVICE


class GoogleCallbackRequest(BaseModel):
    code: str
    redirect_uri: str | None = None
    # PKCE — mobile clients only. Web omits this; Google's token endpoint
    # only requires it when the original /authorize request included a
    # code_challenge, so its presence/absence here is naturally symmetric
    # with what each platform actually sent Google. Never persisted.
    code_verifier: str | None = None
    device_id: str | None = Field(default=None, max_length=255)
    device_name: str | None = Field(default=None, max_length=255)


class AppleFullName(BaseModel):
    """Apple returns the user's name to the *client* only, and only on the
    first authorization — optional, cosmetic, never trusted for identity."""

    model_config = {"extra": "forbid"}

    given_name: str | None = Field(default=None, max_length=100)
    family_name: str | None = Field(default=None, max_length=100)


class AppleCallbackRequest(BaseModel):
    """Native Sign in with Apple. `extra="forbid"`: the backend derives the
    Apple subject, email and verification state from the verified identity
    token only — a client-supplied `sub`/`email`/`email_verified`/`user_id`
    is rejected outright rather than silently ignored.

    `raw_nonce`: the random value the app generated for this sign-in; the
    app must have passed its lowercase-hex SHA-256 to Apple as the request
    nonce.
    """

    model_config = {"extra": "forbid"}

    identity_token: str = Field(min_length=1, max_length=8192)
    authorization_code: str = Field(min_length=1, max_length=1024)
    raw_nonce: str = Field(min_length=16, max_length=256)
    full_name: AppleFullName | None = None
    device_id: str | None = Field(default=None, max_length=255)
    device_name: str | None = Field(default=None, max_length=255)


class AppleLinkRequest(BaseModel):
    model_config = {"extra": "forbid"}

    identity_token: str = Field(min_length=1, max_length=8192)
    authorization_code: str = Field(min_length=1, max_length=1024)
    raw_nonce: str = Field(min_length=16, max_length=256)
    # From POST /auth/step-up/request. Optional within 10 minutes of signing in.
    otp_code: str | None = Field(default=None, min_length=1, max_length=16)


class ProfileUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=255)


class ChangeEmailStartRequest(BaseModel):
    new_email: EmailStr
    # Step-up code, as in `AppleLinkRequest`.
    otp_code: str | None = Field(default=None, min_length=1, max_length=16)


class ChangePhoneStartRequest(BaseModel):
    new_phone: str = Field(max_length=32)
    # Step-up code, as in `AppleLinkRequest`.
    otp_code: str | None = Field(default=None, min_length=1, max_length=16)


class VerifyCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=16)


class RefreshRequest(BaseModel):
    refresh_token: str
    # A random UUIDv4 the client makes for one refresh and saves before sending
    # it. Repeating the request with the same token and the same id returns the
    # same new refresh token when the first answer was lost. As secret as the
    # token itself; never derived from it.
    operation_id: UUID4 | None = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class UserResponse(BaseModel):
    id: UUID
    name: str
    # None only until an account created by `/phone/verify` adds one.
    email: str | None
    phone: str | None
    avatar_url: str | None
    is_active: bool
    # Admin Control Plane project: surfaced so admin-service can render
    # deleted vs. suspended vs. active distinctly — previously omitted
    # entirely, even though `GET /internal/users/{id}` already passed
    # `include_deleted=True` and could return a deleted user with no way
    # for the caller to tell.
    deleted_at: datetime | None = None
    email_verified: bool
    phone_verified: bool
    google_linked: bool
    # Sign in with Apple (additive). Computed from `auth.user_identities`,
    # so callers pass it in explicitly — see `from_user`.
    apple_linked: bool = False
    # The account still needs a name and a verified email.
    onboarding_required: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def from_user(cls, user, *, apple_linked: bool = False) -> "UserResponse":
        return cls(
            id=user.id,
            name=user.name,
            email=user.email,
            phone=user.phone,
            avatar_url=user.avatar_url,
            is_active=user.is_active,
            deleted_at=user.deleted_at,
            email_verified=user.email_verified_at is not None,
            phone_verified=user.phone_verified_at is not None,
            google_linked=user.google_id is not None,
            apple_linked=apple_linked,
            onboarding_required=user.email is None,
            created_at=user.created_at,
        )


class SessionResponse(BaseModel):
    id: UUID
    device_name: str | None
    browser: str | None
    os: str | None
    login_method: str
    created_at: datetime
    last_seen_at: datetime | None
    is_current: bool


class LoginHistoryEntryResponse(BaseModel):
    browser: str | None
    os: str | None
    login_method: str
    created_at: datetime
    last_seen_at: datetime | None
    active: bool


# ------------------------------------------------------------------
# Admin lifecycle (Admin Control Plane project) — consumed only by
# `app/api/v1/internal_users.py`, admin-service-credential-gated.
# ------------------------------------------------------------------
class AdminUpdateUserRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=32)


class AdminSetUserStatusRequest(BaseModel):
    model_config = {"extra": "forbid"}

    is_active: bool
    reason: str | None = Field(default=None, max_length=1000)


class AdminDeleteUserRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reason: str = Field(min_length=1, max_length=1000)
