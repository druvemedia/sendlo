"""The `automation.message_templates` table: a creator's reusable message
text (Foundation Sprint, Feature 3) — edit one template, every automation
that references it updates, rather than duplicating message text into
every `automations.message_template` row.

Not yet referenced by `automations` — that wiring (`automations.template_id`)
is future workflow-engine work; this table stands alone today as a CRUD
resource the frontend can build a template library against.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import MessageTemplateType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class MessageTemplate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A creator's reusable, named message template."""

    __tablename__ = "message_templates"

    # No database FK to auth.users — see app/models/user.py in auth-service.
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[MessageTemplateType] = mapped_column(
        Enum(
            MessageTemplateType,
            name="message_template_type_enum",
            # Must match Base.metadata.schema — see the same note on
            # Automation.match_type.
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=MessageTemplateType.GENERIC,
        server_default=MessageTemplateType.GENERIC.value,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Computed server-side from `content` at create/update time (see
    # `MessageTemplateService`) — never independently client-editable, so
    # it can't drift from what `content` actually contains.
    variables: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")

    # Soft delete: NULL means active. Same reasoning as `Automation.deleted_at`
    # — a template could be referenced elsewhere later (workflow steps),
    # so a hard delete would leave a dangling reference.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Optimistic concurrency control — same reasoning and mechanism as
    # `Automation.version`: two concurrent `PATCH` requests to the same
    # template shouldn't silently clobber each other.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __mapper_args__ = {"version_id_col": version}

    __table_args__ = (
        Index("ix_message_templates_user_id_deleted_at", "user_id", "deleted_at"),
    )
