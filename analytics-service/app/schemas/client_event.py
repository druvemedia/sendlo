"""Request schema for `POST /api/v1/analytics/events` — client-side
(web/mobile) product events only. See `app/services/client_event_service.py`
for the allowlist and the business-critical-data exclusion rule.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from sendlo_shared.utils import utcnow


class ClientEventIn(BaseModel):
    event_name: str
    occurred_at: datetime = Field(default_factory=utcnow)
    platform: Literal["web", "ios", "android"]
    properties: dict = Field(default_factory=dict)


class ClientEventBatchIn(BaseModel):
    events: list[ClientEventIn]
