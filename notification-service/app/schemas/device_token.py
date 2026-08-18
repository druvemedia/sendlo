"""Request/response shapes for `/notifications/device-tokens` (plan §6b,
Gate 5). `credential` is intentionally never echoed back in the response —
there is no legitimate reason for the client to re-read the exact token
it just submitted, and it matches plan §14's "never surface a raw push
credential in an API response" principle already applied to the admin
support view.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel


class RegisterDeviceTokenRequest(BaseModel):
    platform: str
    device_id: str
    credential: dict


class DeviceTokenResponse(BaseModel):
    id: uuid.UUID
    platform: str
    device_id: str
    is_valid: bool
    last_used_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}
