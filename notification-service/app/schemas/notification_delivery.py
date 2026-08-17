"""Response shape for `/internal/deliveries/*` (plan §6a) — the admin
"delivery analytics and failures" view. `variables`/`last_error` are
included since neither can ever contain a secret (plan §5/§14 — OTP never
reaches this table at all); `last_error` is expected to already be
redaction-scrubbed by the writer, not re-scrubbed here.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel


class NotificationDeliveryResponse(BaseModel):
    id: uuid.UUID
    notification_key: str
    channel: str
    recipient_user_id: uuid.UUID | None
    recipient_admin_user_id: uuid.UUID | None
    campaign_id: uuid.UUID | None
    triggering_event_id: str | None
    status: str
    provider: str | None
    provider_message_id: str | None
    attempts: int
    next_retry_at: datetime | None
    last_error: str | None
    scheduled_for: datetime | None
    sent_at: datetime | None
    delivered_at: datetime | None
    failed_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}
