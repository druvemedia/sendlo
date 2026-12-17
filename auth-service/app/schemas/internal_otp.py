from typing import Literal

from pydantic import BaseModel, Field

AdminOtpChannel = Literal["admin_email", "admin_phone"]


class InternalOtpRequestRequest(BaseModel):
    channel: AdminOtpChannel = "admin_email"
    identifier: str = Field(min_length=3, max_length=255)
    # False for an identifier that may not sign in: admin-service still gets
    # the normal response and limits, but nothing is sent (no enumeration).
    deliver: bool = True
    # The admin's own address, as admin-service saw it. The peer address here
    # is always admin-service itself.
    ip_address: str | None = Field(default=None, max_length=64)


class InternalOtpVerifyRequest(BaseModel):
    channel: AdminOtpChannel = "admin_email"
    identifier: str = Field(min_length=3, max_length=255)
    code: str = Field(min_length=1, max_length=16)
