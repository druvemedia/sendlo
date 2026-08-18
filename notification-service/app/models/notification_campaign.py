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

from sqlalchemy import DateTime, Enum, Index, Integer, String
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
    # Gate 7: the audience resolved by admin-service (the only service
    # holding the cross-service credentials needed to query payment-
    # service/usage-service/instagram-service's audience-relevant data) at
    # the moment the campaign is committed to send — a frozen list of user
    # id strings, not re-resolved later. Deliberately a snapshot, not a
    # live re-query on every worker tick: the campaign record must stay
    # auditable ("exactly who was targeted"), and a user's plan/status
    # changing between scheduling and actual send time shouldn't silently
    # change who gets notified.
    resolved_recipient_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Gate 7: batch-fan-out cursor into `resolved_recipient_ids` — the
    # worker advances this by up to the configured batch size per tick
    # rather than re-deriving "who's left" from `notification_deliveries`
    # every tick. Safe under a crash/retry: re-processing the same batch
    # range is a no-op via `create_if_not_duplicate`'s existing campaign
    # dedup index, never a duplicate send.
    next_batch_offset: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        # The worker's own sweep query — due SCHEDULED campaigns and
        # in-progress SENDING ones — same "index the poll query" discipline
        # as `ix_notification_deliveries_status_retry`.
        Index("ix_notification_campaigns_status_scheduled_for", "status", "scheduled_for"),
    )
