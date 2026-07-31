"""The `instagram.workflow_executions` table: one row per `AutomationMatchedEvent`
carrying a `workflow_id` (i.e. every match against a workflow-enabled
automation), analogous to `MessageDelivery` for the legacy single-step path
— see that model's docstring for the idempotency/audit-trail reasoning,
which applies identically here.

`workflow_id`/`workflow_version` are copied from the triggering event at
creation time and never re-read from `WorkflowVersion` afterward — this row
plus its `WorkflowExecutionStep` children are this execution's own
immutable copy (see `WorkflowVersion`'s docstring on why: an in-flight
execution must survive a later workflow edit unaffected).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import WorkflowExecutionStatus
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WorkflowExecution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "workflow_executions"

    # The triggering AutomationMatchedEvent's event_id — the idempotency key,
    # same role as MessageDelivery.event_id.
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)

    automation_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    instagram_account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    workflow_version: Mapped[int] = mapped_column(Integer, nullable=False)

    recipient_id: Mapped[str] = mapped_column(String(255), nullable=False)
    comment_id: Mapped[str] = mapped_column(String(255), nullable=False)
    comment_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Milestone M1.5: the raw per-match data VariableResolver needs to
    # render `{{username}}`/`{{keyword}}`/`{{comment}}` at send time —
    # captured once at intake from AutomationMatchedEvent, never re-derived
    # (this execution never queries automation-service again). `link` is
    # NOT here on purpose: it's a workflow-*definition* property (fixed at
    # publish time, same for every execution of this version), so it lives
    # in the step's own `config` snapshot instead — see SendDMExecutor.
    matched_keyword: Mapped[str] = mapped_column(String(255), nullable=False)
    commenter_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    comment_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Which WorkflowExecutionStep.step_order is next due — NULL once
    # COMPLETED/FAILED. workflow_worker's polling query filters on this
    # alongside each step row's own next_retry_at.
    current_step_order: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # PENDING until workflow_worker actually picks up the first step
    # (Milestone 4, Checkpoint 4.2's WorkflowEngine.advance() is what moves
    # this to IN_PROGRESS) — created alongside its step rows in the same
    # transaction, but "the rows exist" and "something is actively running"
    # are different facts; this column reflects the latter.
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
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Set once by `WorkflowEngine.resume_from_message` the first time a real
    # inbound message resumes a WAIT_FOR_MESSAGE step on this execution.
    # `SendDMExecutor` reads this to pick a transport: Private Reply
    # (comment_id-keyed, valid before any reply — see SendDMExecutor's
    # docstring) is a one-shot capability per comment and Meta rejects a
    # second use of it (confirmed live), so any SEND_DM step after a real
    # conversation has opened must use the regular Send API instead. A
    # capability decision keyed on conversation state, not on a step's
    # ordinal position in the workflow — a later SEND_DM before any reply
    # still needs Private Reply, and a future DM-triggered workflow's first
    # SEND_DM would need the Send API from the start.
    conversation_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (UniqueConstraint("event_id", name="uq_workflow_executions_event_id"),)
