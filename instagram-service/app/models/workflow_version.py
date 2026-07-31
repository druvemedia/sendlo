"""The `instagram.workflow_versions` table: a durable, materialized replica
of one published workflow version from automation-service, populated by
consuming `WorkflowPublishedEvent` (see `app/workers/workflow_definition_consumer.py`,
added in a later milestone) — never fetched synchronously from
automation-service.

Durable Postgres, not a Redis cache: a workflow definition is configuration
needed for the lifetime of an execution (which may include a multi-day
delayed step), not disposable state a cache-miss can silently rebuild — see
the two real incidents this session where a Redis flush/expiry corrupted
state that mattered.

`workflow_id` is automation-service's `workflows.id` for the exact version
this row mirrors (its own separate `id` here is this table's own PK, same
"own PK + a separate unique external-identifier column" convention as
`CreatorMedia.platform_media_id`) — a plain UUID column with no DB FK
(cross-service, same reasoning as `Automation.instagram_account_id`).
Append-only: every published version gets its own row, never updated or
deleted, since an in-flight execution may still need an old version's steps
long after a newer one is published.

Uniqueness is enforced two ways, deliberately overlapping: `workflow_id`
alone is already unique in automation-service's model (a new row/id is
minted on every edit — see `Workflow`'s docstring there), which is what
`WorkflowExecution.workflow_id`'s FK relies on; `(automation_id, version)`
is ALSO enforced so a lookup/idempotency-check never depends on the caller
already knowing the specific `workflow_id` in advance, and so this table's
natural key matches automation-service's own `workflows` table exactly.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class WorkflowVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "workflow_versions"

    # automation-service's workflows.id for this exact version. Globally
    # unique on its own (automation-service mints a new id per version), so
    # the lookup key for "materialize this version" is this column alone.
    workflow_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Denormalized from the event — also the other half of this table's
    # natural key (see __table_args__), not just for debugging.
    automation_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # The compiled step list at publish time — see WorkflowPublishedEvent.
    # Copied verbatim into `workflow_execution_steps` at execution-creation
    # time; never re-read after that (this row is consulted exactly once
    # per execution, at creation).
    steps: Mapped[list] = mapped_column(JSONB, nullable=False)
    # sha256 of the canonicalized payload — lets the consumer detect a
    # replayed/duplicate WorkflowPublishedEvent cheaply and skip re-storing
    # identical data, and gives a corruption-detection signal independent
    # of `workflow_id` uniqueness alone.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # The event's own `occurred_at` (when automation-service published this
    # version), not this row's `created_at` (when the replica was written) —
    # the two can drift under RabbitMQ redelivery/backpressure, and "when did
    # this version go live" is an operational question about the former.
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("workflow_id", name="uq_workflow_versions_workflow_id"),
        UniqueConstraint("automation_id", "version", name="uq_workflow_versions_automation_version"),
    )
