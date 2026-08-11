from pydantic import BaseModel, EmailStr, Field


class CreateAdminRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=255)


class SetActiveRequest(BaseModel):
    is_active: bool


class RoleAssignmentRequest(BaseModel):
    role: str = Field(min_length=1, max_length=50)
