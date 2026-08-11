from pydantic import BaseModel, EmailStr, Field


class BootstrapRequest(BaseModel):
    secret: str
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=255)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=255)


class RefreshRequest(BaseModel):
    refresh_token: str


class AdminUserResponse(BaseModel):
    id: str
    email: str
    name: str
    is_active: bool
    password_reset_required: bool = False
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
