"""`notification.notification_campaigns` — manual Super Admin sends (plan
H2/§5). `scheduled_for` + `status` double as the schedule queue (a poller
queries `WHERE status='SCHEDULED' AND scheduled_for <= now()`, the same
DB-polling shape as `subscription_worker`/`workflow_worker`) — deliberately
no separate `scheduled_sends` table, avoiding two sources of truth for one
concept. Sent/delivered/failed counts are NOT stored here — they are
computed on read via an aggregate query against `notification_deliveries
WHERE campaign_id = ...`, per plan §5's explicit "not a separate source of
truth" requirement.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import CampaignStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationCampaign(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_campaigns"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    notification_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Set only when NOT using a published template — still rendered through
    # `sendlo_shared.templates.TemplateRenderer`, never raw HTML stored or
    # executed (plan §5/H2).
    ad_hoc_content: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    segment_filter: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    channels: Mapped[list] = mapped_column(JSONB, nullable=False)
    status: Mapped[CampaignStatus] = mapped_column(
        Enum(
            CampaignStatus, name="notification_campaign_status_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=CampaignStatus.DRAFT,
        server_default=CampaignStatus.DRAFT.value,
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    audience_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
