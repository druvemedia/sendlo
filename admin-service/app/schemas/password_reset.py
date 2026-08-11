from pydantic import BaseModel, EmailStr, Field


class RequestResetRequest(BaseModel):
    email: EmailStr


class ConfirmResetRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=1, max_length=16)
    new_password: str = Field(min_length=8, max_length=255)
