"""The `instagram.workflow_execution_steps` table: one row per step in a
specific `WorkflowExecution`, created all at once (all PENDING) when the
execution itself is created — copied verbatim from `WorkflowVersion.steps`,
never re-read from there again. Retry state (`attempts`/`next_retry_at`)
lives on the step, not the execution, since each step is its own unit of
work for `workflow_worker` — matches `MessageDelivery`'s retry bookkeeping,
just one level more granular.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import WorkflowExecutionStatus
from sendlo_shared.enums import StepType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WorkflowExecutionStep(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "workflow_execution_steps"

    workflow_execution_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("instagram.workflow_executions.id"), nullable=False, index=True
    )
    step_order: Mapped[int] = mapped_column(Integer, nullable=False)
    step_type: Mapped[StepType] = mapped_column(
        Enum(
            StepType,
            name="step_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # This execution's own immutable copy of WorkflowVersion.steps[step_order]
    # config — see this table's docstring.
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)

    status: Mapped[WorkflowExecutionStatus] = mapped_column(
        Enum(
            WorkflowExecutionStatus,
            name="workflow_execution_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=WorkflowExecutionStatus.PENDING,
        server_default=WorkflowExecutionStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Precomputed at completion (finished_at - started_at) to avoid
    # recalculating it in future analytics queries.
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Only ever set for a WAIT_FOR_MESSAGE step while it's WAITING — an
    # absolute deadline (not a duration), same reasoning as every other
    # scheduled-time column in this codebase (e.g. `next_retry_at`):
    # computed once at wait-start time, never recomputed relative to "now"
    # on each poll. `workflow_worker`'s timeout sweep fails any WAITING step
    # whose deadline has passed with no matching inbound message.
    interaction_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Only ever set when a WAIT_FOR_MESSAGE step is resolved by
    # `workflow_interaction_consumer` (never by an ordinary executor-run
    # step) — a snapshot of the `InteractionSignal` that resumed it, e.g.
    # `{"interaction_type": "POSTBACK", "payload": "confirm_follow",
    # "title": "I've Followed You"}`. Lets a later step (a future condition/
    # branch step type) or the creator-facing execution log answer "what did
    # they actually tap/type" without re-deriving it from `raw_event` JSON.
    resolved_by: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint("workflow_execution_id", "step_order", name="uq_execution_steps_execution_order"),
    )
