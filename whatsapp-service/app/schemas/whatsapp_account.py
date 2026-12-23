"""Request/response schemas for `/whatsapp/accounts/*`."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enums import AccountHealth
from app.models.whatsapp_account import WhatsAppAccount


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
    # WA-3. `UNKNOWN` means "not checked", not "broken".
    health: AccountHealth
    subscription_status: str

    model_config = {"from_attributes": True}


class WhatsAppAccountHealthResponse(BaseModel):
    whatsapp_account_id: UUID
    health: AccountHealth
    connected: bool
    auth_status: str
    subscription_status: str
    meta_error_code: int | None
    checked_at: datetime | None
    next_check_at: datetime | None
    last_inbound_at: datetime | None

    @classmethod
    def of(cls, account: WhatsAppAccount, *, last_inbound_at: datetime | None) -> "WhatsAppAccountHealthResponse":
        return cls(
            whatsapp_account_id=account.id,
            health=account.health,
            connected=account.connected,
            auth_status=account.auth_status,
            subscription_status=account.subscription_status,
            meta_error_code=account.health_error_code,
            checked_at=account.health_checked_at,
            next_check_at=account.health_next_check_at if account.connected else None,
            last_inbound_at=last_inbound_at,
        )
