from pydantic import BaseModel, EmailStr, Field


class BootstrapRequest(BaseModel):
    secret: str
    name: str = Field(min_length=1, max_length=255)


class SignInCodeRequest(BaseModel):
    phone: str = Field(min_length=1, max_length=32)


class SignInVerifyRequest(BaseModel):
    phone: str = Field(min_length=1, max_length=32)
    code: str = Field(min_length=1, max_length=16)


class EnrollRequest(BaseModel):
    email: EmailStr


class EnrollVerifyRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=1, max_length=16)


class EnrollPhoneRequest(BaseModel):
    enrollment_token: str = Field(min_length=1, max_length=128)
    phone: str = Field(min_length=1, max_length=32)


class EnrollPhoneVerifyRequest(BaseModel):
    enrollment_token: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=16)


class RefreshRequest(BaseModel):
    refresh_token: str


class AdminUserResponse(BaseModel):
    id: str
    email: str
    name: str
    is_active: bool
    # False until the admin has enrolled a mobile number to sign in with.
    phone_enrolled: bool = False
    roles: list[str] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    admin: AdminUserResponse


class RefreshResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class MeResponse(BaseModel):
    admin: AdminUserResponse
    permissions: list[str] = Field(default_factory=list)
