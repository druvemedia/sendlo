"""The `automation.workflows`/`automation.workflow_steps` tables: the
definition side of the workflow engine (see
`docs/INSTAGRAM_AND_AUTOMATION_SERVICE_UPDATES.md` for the full
architecture). automation-service owns *intent* — what a workflow should
do — not execution; that's instagram-service's `workflow_versions`/
`workflow_executions` (a materialized, immutable replica populated via
`WorkflowPublishedEvent`, never queried synchronously from here).

Versioning: `workflows` is 1:many from `automation_id` — every edit creates
a **new row** with an incremented `version`, never an in-place update to an
existing version's `workflow_steps`. `Automation.workflow_id` always points
at whichever version row is currently ACTIVE for that automation; editing a
workflow means creating a new ACTIVE row, archiving the old one, and
repointing `Automation.workflow_id`/`workflow_version` at the new row — see
that model's docstring. This is what lets an in-flight execution in
instagram-service keep running against the version it started on, even
after a creator publishes a newer edit.
"""

import uuid

from sqlalchemy import Boolean, Enum, ForeignKey, Index, Integer, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import WorkflowStatus
from sendlo_shared.enums import StepType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class Workflow(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One published version of an automation's workflow definition."""

    __tablename__ = "workflows"

    # Both tables live in this same service/schema, so — unlike
    # instagram_account_id on Automation — a real FK is appropriate here.
    automation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("automation.automations.id"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    status: Mapped[WorkflowStatus] = mapped_column(
        Enum(
            WorkflowStatus,
            name="workflow_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        default=WorkflowStatus.ACTIVE,
        server_default=WorkflowStatus.ACTIVE.value,
    )

    __table_args__ = (
        UniqueConstraint("automation_id", "version", name="uq_workflows_automation_version"),
        # At most one ACTIVE version per automation at any time.
        Index(
            "ux_workflows_automation_active",
            "automation_id",
            unique=True,
            postgresql_where=(status == WorkflowStatus.ACTIVE),
        ),
    )


class WorkflowStep(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One ordered step within a specific workflow version. Immutable once
    its parent `Workflow` row is published — editing a workflow creates a
    brand new `Workflow` + `WorkflowStep` rows (a new version), it never
    mutates an existing version's steps in place.
    """

    __tablename__ = "workflow_steps"

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("automation.workflows.id"), nullable=False, index=True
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
    # Toggling a step off preserves its configured settings (matches
    # `Automation.enabled`'s soft-disable convention) — a step's absence
    # from the row set entirely (not this flag) is what "feature doesn't
    # exist yet" means at the workflow level.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # Step-type-specific settings (e.g. SEND_DM's message_template/link).
    # Shape varies by step_type — validated by the service layer, not the DB.
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    # Optional per-step guard (e.g. "only if {{keyword}} matched exactly"),
    # deliberately a field on the step rather than a peer "Condition" step
    # type — this isn't a branching/DAG engine.
    condition: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (UniqueConstraint("workflow_id", "step_order", name="uq_workflow_steps_workflow_order"),)
