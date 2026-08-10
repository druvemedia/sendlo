"""Request/response schemas for `/oauth/*` and `/accounts/*`."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class ConnectRequest(BaseModel):
    model_config = {"extra": "forbid"}

    # Which client is starting the flow — determines where /oauth/callback
    # redirects the user back to once Meta's OAuth exchange completes.
    # Defaults to "web" so existing callers sending no body are unaffected.
    platform: Literal["web", "ios", "android"] = "web"


class ConnectResponse(BaseModel):
    authorization_url: str


class InstagramAccountResponse(BaseModel):
    id: UUID
    instagram_user_id: str
    username: str | None
    account_type: str | None
    name: str | None = None
    profile_picture_url: str | None = None
    followers_count: int | None = None
    media_count: int | None = None
    biography: str | None = None
    website: str | None = None
    profile_refreshed_at: datetime | None = None
    connected: bool
    token_expires_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class InstagramStatusResponse(BaseModel):
    """Milestone 10: what the frontend polls to decide whether to show the
    "connect Instagram" prompt vs. the dashboard. Reads the real DB directly
    (this is instagram-service's own data) rather than any cache — no
    indirection needed for a request this service can already answer
    authoritatively.
    """

    connected: bool
    username: str | None = None
    account_type: str | None = None
    token_valid: bool = False
    # No dedicated tracking column exists for webhook-subscription success
    # (subscribing happens unconditionally as part of the same connect flow
    # that sets `connected=True`) — documented simplification, not a real
    # independent signal.
    webhook_subscribed: bool = False
