"""Admin-facing user-lifecycle payloads (Admin Control Plane project) —
mirrors auth-service's own `AdminUpdateUserRequest`/`AdminSetUserStatusRequest`/
`AdminDeleteUserRequest` shapes exactly, same `extra="forbid"` convention as
every other admin-mutation schema in this service."""

from pydantic import BaseModel, Field


class UserUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=32)


class UserSetStatusRequest(BaseModel):
    model_config = {"extra": "forbid"}

    is_active: bool
    reason: str | None = Field(default=None, max_length=1000)


class UserDeleteRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reason: str = Field(min_length=1, max_length=1000)
