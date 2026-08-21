"""Request/response schemas for `/gmb/oauth/*` and `/gmb/accounts/*`."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class ConnectRequest(BaseModel):
    model_config = {"extra": "forbid"}

    platform: Literal["web", "ios", "android"] = "web"


class ConnectResponse(BaseModel):
    authorization_url: str


class GmbAccountResponse(BaseModel):
    id: UUID
    google_user_id: str
    email: str | None
    connected: bool
    token_expires_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}
