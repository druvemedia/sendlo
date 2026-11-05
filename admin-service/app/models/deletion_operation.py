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

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin

# DeletionOperation.type values.
TYPE_USER_HARD_DELETE = "USER_HARD_DELETE"  # manual, inline saga (unchanged)
TYPE_ACCOUNT_DELETION_REQUEST = "ACCOUNT_DELETION_REQUEST"  # Sendlo V1.1.2 worker-driven

# DeletionOperation.status values.
OPERATION_IN_PROGRESS = "IN_PROGRESS"
OPERATION_COMPLETED = "COMPLETED"
OPERATION_PARTIALLY_FAILED = "PARTIALLY_FAILED"  # USER_HARD_DELETE only
# ACCOUNT_DELETION_REQUEST only (Sendlo V1.1.2) — both are non-terminal:
OPERATION_BLOCKED = "BLOCKED"  # only not-yet-implemented (V1.1.3) cleanup remains
OPERATION_NEEDS_ATTENTION = "NEEDS_ATTENTION"  # a step exhausted its retries (dead letter)

# DeletionOperationStep.status values.
STEP_PENDING = "PENDING"
STEP_IN_PROGRESS = "IN_PROGRESS"
STEP_COMPLETED = "COMPLETED"
STEP_FAILED = "FAILED"  # worker path: failed, retry scheduled at `next_attempt_at`
# ACCOUNT_DELETION_REQUEST only (Sendlo V1.1.2):
STEP_DEAD = "DEAD"  # max attempts exhausted; only a SUPER_ADMIN retry re-arms it
STEP_BLOCKED = "BLOCKED"  # required cleanup with no implementation yet (tracked V1.1.3 dependency)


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

    # Sendlo V1.1.2 (worker-driven ACCOUNT_DELETION_REQUEST operations only;
    # NULL on every USER_HARD_DELETE row). See migration b5d9e3a7c1f4.
    deletion_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    request_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("uq_deletion_operations_deletion_request_id", "deletion_request_id", unique=True),)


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

    # Sendlo V1.1.2 worker path. `next_attempt_at` is computed by the DB
    # clock; `error_code` is a classification (e.g. "EXTERNAL_SERVICE_ERROR"),
    # never a downstream message.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)


class WorkerHeartbeat(Base):
    """`admin.worker_heartbeats` — one row per worker process instance,
    upserted every pass (Sendlo V1.1.2). Lets the operational health
    endpoint tell a live worker from a dead one without Docker access."""

    __tablename__ = "worker_heartbeats"

    instance_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    worker_name: Mapped[str] = mapped_column(String(100), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_pass_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_pass_error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_worker_heartbeats_worker_name_last_beat_at", "worker_name", "last_beat_at"),)
