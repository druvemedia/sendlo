"""`notification.notification_template_versions` — append-only version
history for a `NotificationTemplate`. Publish/rollback both work by
inserting a NEW row (rollback = a new version whose `content` is copied
from an old one, then published) — history is never mutated, matching
every other append-only history table in this codebase (e.g. admin audit
log, `DeletionOperationStep`).

"At most one PUBLISHED version per template" is enforced by the partial
unique index below (`ux_notification_template_versions_one_published`)
rather than a denormalized `active_version_id` pointer column on
`NotificationTemplate` — the two tables would otherwise need a circular FK
(`notification_templates.active_version_id` -> here, `template_id` -> back
to `notification_templates`), the same class of problem automation-service
hit with `Automation.workflow_id`/`Workflow.automation_id`. Querying
`WHERE template_id = :id AND status = 'PUBLISHED'` is cheap (one indexed
row) and needs no `use_alter`/deferred-constraint machinery. Same partial-
unique-index idiom payment-service's `Subscription.ux_subscriptions_user_
active` already uses for an analogous "at most one X per Y" rule.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import TemplateVersionStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class NotificationTemplateVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "notification_template_versions"

    template_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            f"{Base.metadata.schema}.notification_templates.id",
            name="fk_notification_template_versions_template_id",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[TemplateVersionStatus] = mapped_column(
        Enum(
            TemplateVersionStatus, name="notification_template_version_status_enum", schema=Base.metadata.schema,
            native_enum=True, values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=TemplateVersionStatus.DRAFT,
        server_default=TemplateVersionStatus.DRAFT.value,
    )
    # Shape varies by the parent template's `channel` — see plan §11 for the
    # EMAIL/PUSH/IN_APP/SMS content shapes. Never raw HTML: EMAIL content is
    # a `{subject, preheader, blocks: [...]}` structure rendered through a
    # fixed block-to-HTML mapping, not stored markup.
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Computed at save time from `content`'s `{{...}}` tokens, validated
    # against the notification_key's fixed variable allowlist (plan §11) —
    # stored for the admin UI's "this template references: ..." display.
    variables_used: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    created_by: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("template_id", "version_number", name="uq_notification_template_versions_template_version"),
        Index(
            "ux_notification_template_versions_one_published",
            "template_id",
            unique=True,
            postgresql_where=status == TemplateVersionStatus.PUBLISHED,
        ),
    )
