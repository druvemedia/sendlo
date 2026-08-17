"""The `admin.deletion_operations`/`admin.deletion_operation_steps` tables
— tracking state for admin-service's cross-service hard-delete sagas
(Super Admin Control Plane project, Part C/H5 of the plan). A hard delete
of a user (or, later, a subscription) touches multiple owning services with
no distributed transaction across them — this is the mechanism that keeps
the spec's own "never pretend a distributed operation is atomic" promise
mechanically true: the API returns `202 Accepted` + an `operation_id`
immediately, and this table is the durable, queryable record of what
actually happened, service by service, including partial failure and
per-step retry.

`DeletionOperation.type` is a plain string, not a native Postgres enum
(matches this service's existing lighter-weight convention — see
`AdminAuditLog.action`) — `"USER_HARD_DELETE"` today, structured to also
carry `"SUBSCRIPTION_HARD_DELETE"` later without a schema change.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

# DeletionOperation.status values.
OPERATION_IN_PROGRESS = "IN_PROGRESS"
OPERATION_COMPLETED = "COMPLETED"
OPERATION_PARTIALLY_FAILED = "PARTIALLY_FAILED"

# DeletionOperationStep.status values.
STEP_PENDING = "PENDING"
STEP_IN_PROGRESS = "IN_PROGRESS"
STEP_COMPLETED = "COMPLETED"
STEP_FAILED = "FAILED"


class DeletionOperation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "deletion_operations"

    type: Mapped[str] = mapped_column(String(50), nullable=False)
    target_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=OPERATION_IN_PROGRESS)
    initiated_by_admin_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    action_id: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeletionOperationStep(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "deletion_operation_steps"

    operation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("deletion_operations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    service: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=STEP_PENDING)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The purge endpoint's own response payload (e.g.
    # {"automations_deleted": 4, "workflows_deleted": 2, ...}) — kept for
    # operator visibility ("what actually got deleted"), never re-derived.
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
