"""Response shapes for `/internal/instagram-accounts/*` — the admin-scoped
API consumed only by admin-service (Super Admin Control Plane project).

`InternalInstagramAccountResponse` deliberately has NO `access_token`
field, same as the creator-facing `InstagramAccountResponse`
(`app/schemas/oauth.py`) — confirmed by this project's own audit that no
existing response schema in this service ever serializes it. `token_valid`
is derived the same way `GET /instagram/status` derives it (never a raw
token value), so an admin can see connection health without the underlying
secret ever leaving the database.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class InternalInstagramAccountResponse(BaseModel):
    id: UUID
    user_id: UUID
    instagram_user_id: str
    username: str | None
    name: str | None
    account_type: str | None
    connected: bool
    token_valid: bool
    token_expires_at: datetime | None
    last_refreshed_at: datetime | None
    followers_count: int | None
    media_count: int | None
    profile_refreshed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InternalInstagramSummaryResponse(BaseModel):
    """`GET /internal/instagram-accounts/summary` — the Admin Panel's
    Instagram overview tile."""

    total: int
    connected: int
    disconnected: int
    token_expired: int
