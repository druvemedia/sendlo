"""Request/response schemas for `/whatsapp/accounts/*`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class ConnectRequest(BaseModel):
    model_config = {"extra": "forbid"}

    waba_id: str = Field(min_length=1, max_length=255)
    phone_number_id: str = Field(min_length=1, max_length=255)
    access_token: str = Field(min_length=1)


class WhatsAppAccountResponse(BaseModel):
    id: UUID
    waba_id: str
    phone_number_id: str
    display_phone_number: str | None
    verified_name: str | None
    connected: bool
    created_at: datetime

    model_config = {"from_attributes": True}
