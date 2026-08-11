from pydantic import BaseModel, EmailStr, Field


class InternalOtpRequestRequest(BaseModel):
    identifier: EmailStr


class InternalOtpVerifyRequest(BaseModel):
    identifier: EmailStr
    code: str = Field(min_length=1, max_length=16)
