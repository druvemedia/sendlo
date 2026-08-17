"""Persistence for `WorkflowExecution`/`WorkflowExecutionStep`. Same shape
as `MessageDeliveryRepository`: intake (`create_if_not_duplicate` +
`create_steps`) and worker-side state transitions
(`mark_step_running`/`mark_step_completed`/`mark_step_failed`,
`mark_execution_running`/`mark_execution_completed`/`mark_execution_failed`)
live in one file, since both sides operate on the same two tables.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import WorkflowExecutionStatus
from app.models.workflow_execution import WorkflowExecution
from app.models.workflow_execution_step import WorkflowExecutionStep
from sendlo_shared.enums import StepType


class WorkflowExecutionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Intake (Checkpoint 4.1)
    # ------------------------------------------------------------------
    async def create_if_not_duplicate(
        self,
        *,
        event_id: str,
        automation_id: uuid.UUID,
        user_id: uuid.UUID,
        instagram_account_id: uuid.UUID,
        workflow_id: uuid.UUID,
        workflow_version: int,
        recipient_id: str,
        comment_id: str,
        comment_created_at: datetime,
        matched_keyword: str,
        commenter_username: str | None = None,
        comment_text: str | None = None,
    ) -> WorkflowExecution | None:
        """Insert a PENDING execution row, or return `None` if `event_id`
        was already recorded. Same `begin_nested()`/`IntegrityError` shape
        as `MessageDeliveryRepository.create_if_not_duplicate`.
        """
        try:
            async with self._session.begin_nested():
                execution = WorkflowExecution(
                    event_id=event_id,
                    automation_id=automation_id,
                    user_id=user_id,
                    instagram_account_id=instagram_account_id,
                    workflow_id=workflow_id,
                    workflow_version=workflow_version,
                    recipient_id=recipient_id,
                    comment_id=comment_id,
                    comment_created_at=comment_created_at,
                    matched_keyword=matched_keyword,
                    commenter_username=commenter_username,
                    comment_text=comment_text,
                )
                self._session.add(execution)
                await self._session.flush()
        except IntegrityError:
            return None
        return execution

    async def create_steps(
        self, *, workflow_execution_id: uuid.UUID, steps: list[dict]
    ) -> list[WorkflowExecutionStep]:
        """`steps` items: `{step_order, step_type, config}` — this
        execution's own immutable copy of `WorkflowVersion.steps`, snapshot
        at creation time. Never re-read from `workflow_versions` again.
        """
        rows = [
            WorkflowExecutionStep(
                workflow_execution_id=workflow_execution_id,
                step_order=step["step_order"],
                step_type=StepType(step["step_type"]),
                config=step.get("config", {}),
            )
            for step in steps
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return sorted(rows, key=lambda row: row.step_order)

    async def get_by_event_id(self, event_id: str) -> WorkflowExecution | None:
        stmt = select(WorkflowExecution).where(WorkflowExecution.event_id == event_id)
        return await self._session.scalar(stmt)

    async def get_by_id(self, execution_id: uuid.UUID) -> WorkflowExecution | None:
        return await self._session.get(WorkflowExecution, execution_id)

    async def list_due(self, *, limit: int = 100) -> list[WorkflowExecution]:
        """`workflow_worker`'s polling query: non-terminal executions, ready
        to be advanced by one more step. No `next_retry_at` filter yet — see
        `WorkflowEngine`'s module docstring on why retry/backoff isn't part
        of this milestone; every non-terminal execution is "due" for now.
        """
        stmt = (
            select(WorkflowExecution)
            .where(
                WorkflowExecution.status.in_(
                    [WorkflowExecutionStatus.PENDING, WorkflowExecutionStatus.IN_PROGRESS]
                )
            )
            .order_by(WorkflowExecution.created_at)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def list_steps_for_execution(self, workflow_execution_id: uuid.UUID) -> list[WorkflowExecutionStep]:
        stmt = (
            select(WorkflowExecutionStep)
            .where(WorkflowExecutionStep.workflow_execution_id == workflow_execution_id)
            .order_by(WorkflowExecutionStep.step_order)
        )
        return list(await self._session.scalars(stmt))

    # ------------------------------------------------------------------
    # Orchestration (Checkpoint 4.2 — WorkflowEngine)
    # ------------------------------------------------------------------
    async def get_next_pending_step(self, workflow_execution_id: uuid.UUID) -> WorkflowExecutionStep | None:
        stmt = (
            select(WorkflowExecutionStep)
            .where(
                WorkflowExecutionStep.workflow_execution_id == workflow_execution_id,
                WorkflowExecutionStep.status == WorkflowExecutionStatus.PENDING,
            )
            .order_by(WorkflowExecutionStep.step_order)
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def mark_execution_running(self, execution: WorkflowExecution) -> None:
        if execution.status == WorkflowExecutionStatus.PENDING:
            execution.status = WorkflowExecutionStatus.IN_PROGRESS
            execution.started_at = datetime.now(timezone.utc)
            await self._session.flush()

    async def mark_execution_completed(self, execution: WorkflowExecution) -> None:
        execution.status = WorkflowExecutionStatus.COMPLETED
        execution.completed_at = datetime.now(timezone.utc)
        execution.current_step_order = None
        await self._session.flush()

    async def mark_execution_failed(self, execution: WorkflowExecution) -> None:
        execution.status = WorkflowExecutionStatus.FAILED
        execution.completed_at = datetime.now(timezone.utc)
        execution.current_step_order = None
        await self._session.flush()

    async def mark_execution_skipped(self, execution: WorkflowExecution) -> None:
        """A deliberate non-execution (business-policy decision), not a
        failure — see `WorkflowExecutionStatus.SKIPPED`'s docstring.
        """
        execution.status = WorkflowExecutionStatus.SKIPPED
        execution.completed_at = datetime.now(timezone.utc)
        execution.current_step_order = None
        await self._session.flush()

    async def mark_step_running(self, step: WorkflowExecutionStep) -> None:
        step.status = WorkflowExecutionStatus.IN_PROGRESS
        step.started_at = datetime.now(timezone.utc)
        step.attempts += 1
        await self._session.flush()

    # ------------------------------------------------------------------
    # WAIT_FOR_MESSAGE (engine-owned, not executor-dispatched — see
    # sendlo_shared.enums.StepType.WAIT_FOR_MESSAGE's docstring)
    # ------------------------------------------------------------------
    async def mark_step_waiting(self, step: WorkflowExecutionStep, *, expires_at: datetime) -> None:
        step.status = WorkflowExecutionStatus.WAITING
        step.started_at = datetime.now(timezone.utc)
        step.interaction_expires_at = expires_at
        step.attempts += 1
        await self._session.flush()

    async def mark_execution_waiting(self, execution: WorkflowExecution) -> None:
        execution.status = WorkflowExecutionStatus.WAITING
        await self._session.flush()

    async def mark_step_skipped(self, step: WorkflowExecutionStep, *, reason: str) -> None:
        """Defense-in-depth path: `automation_matched_consumer`'s intake-time
        check should catch a concurrent-wait conflict before this step ever
        starts, but a race between two intakes could still reach here — see
        `WorkflowEngine._start_waiting`.
        """
        step.status = WorkflowExecutionStatus.SKIPPED
        step.finished_at = datetime.now(timezone.utc)
        step.last_error = reason
        if step.started_at is not None:
            step.duration_ms = int((step.finished_at - step.started_at).total_seconds() * 1000)
        await self._session.flush()

    async def try_mark_waiting(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, expires_at: datetime
    ) -> bool:
        """Atomically marks both `step` and `execution` WAITING, inside a
        SAVEPOINT (`begin_nested()`) rather than two separate flushes — so
        the partial unique index on `(instagram_account_id, recipient_id)
        WHERE status='WAITING'` rejecting a racing second WAIT_FOR_MESSAGE
        rolls back only this attempt, not the caller's whole transaction
        (same `begin_nested()`/`IntegrityError` idiom as
        `WorkflowVersionRepository.create_if_not_duplicate`). Returns False
        on conflict, True on success.
        """
        try:
            async with self._session.begin_nested():
                step.status = WorkflowExecutionStatus.WAITING
                step.started_at = datetime.now(timezone.utc)
                step.interaction_expires_at = expires_at
                step.attempts += 1
                execution.status = WorkflowExecutionStatus.WAITING
                await self._session.flush()
        except IntegrityError:
            return False
        return True

    async def extend_waiting_step(self, step: WorkflowExecutionStep, *, expires_at: datetime) -> None:
        """Re-arms an ALREADY-WAITING step's deadline and increments its
        attempt count, without touching its status (still WAITING) or
        `started_at` (unchanged — reflects when the step first began
        waiting, not this particular retry). Used by `FOLLOW_GATE`'s
        NOT_FOLLOWING/transient-error retry loop
        (`WorkflowEngine.resume_follow_gate`) — the one gap
        `WAIT_FOR_MESSAGE`'s own state machine never needed: nothing else
        in this codebase returns a step to WAITING after it's already
        reached that state once.
        """
        step.interaction_expires_at = expires_at
        step.attempts += 1
        await self._session.flush()

    async def mark_conversation_opened(self, execution: WorkflowExecution) -> None:
        """Set once, the first time a real inbound message resumes this
        execution — see `WorkflowExecution.conversation_open`'s docstring.
        """
        execution.conversation_open = True
        await self._session.flush()

    async def mark_execution_resumed(self, execution: WorkflowExecution) -> None:
        """Returns a WAITING execution to IN_PROGRESS once its WAIT_FOR_MESSAGE
        step has been resolved — the next `workflow_worker` poll pass picks
        it back up via `list_due()` and advances it normally.
        """
        execution.status = WorkflowExecutionStatus.IN_PROGRESS
        await self._session.flush()

    async def get_waiting_execution(
        self, *, instagram_account_id: uuid.UUID, sender_id: str
    ) -> WorkflowExecution | None:
        """Correlates an inbound `InstagramMessageReceivedEvent` back to the
        `WorkflowExecution` it should resume. `recipient_id` (captured at
        intake from the *original* comment match) is the same fan's
        Instagram-scoped id as the inbound message's `sender_id` — no
        separate conversation/thread table is needed for this lookup.
        """
        stmt = (
            select(WorkflowExecution)
            .where(
                WorkflowExecution.status == WorkflowExecutionStatus.WAITING,
                WorkflowExecution.instagram_account_id == instagram_account_id,
                WorkflowExecution.recipient_id == sender_id,
            )
            .order_by(WorkflowExecution.started_at)
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def get_waiting_step(self, workflow_execution_id: uuid.UUID) -> WorkflowExecutionStep | None:
        stmt = (
            select(WorkflowExecutionStep)
            .where(
                WorkflowExecutionStep.workflow_execution_id == workflow_execution_id,
                WorkflowExecutionStep.status == WorkflowExecutionStatus.WAITING,
            )
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def list_expired_waits(
        self, *, limit: int = 100
    ) -> list[tuple[WorkflowExecution, WorkflowExecutionStep]]:
        """`workflow_worker`'s timeout sweep: WAITING steps whose deadline
        has passed with no matching inbound message, paired with their
        parent execution.
        """
        now = datetime.now(timezone.utc)
        stmt = (
            select(WorkflowExecutionStep, WorkflowExecution)
            .join(WorkflowExecution, WorkflowExecution.id == WorkflowExecutionStep.workflow_execution_id)
            .where(
                WorkflowExecutionStep.status == WorkflowExecutionStatus.WAITING,
                WorkflowExecutionStep.interaction_expires_at.is_not(None),
                WorkflowExecutionStep.interaction_expires_at <= now,
            )
            .order_by(WorkflowExecutionStep.interaction_expires_at)
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(execution, step) for step, execution in rows]

    async def mark_step_completed(self, step: WorkflowExecutionStep) -> None:
        step.status = WorkflowExecutionStatus.COMPLETED
        step.finished_at = datetime.now(timezone.utc)
        if step.started_at is not None:
            step.duration_ms = int((step.finished_at - step.started_at).total_seconds() * 1000)
        await self._session.flush()

    async def mark_step_completed_with_resolution(
        self, step: WorkflowExecutionStep, *, resolved_by: dict
    ) -> None:
        """Same as `mark_step_completed`, plus recording what actually
        resolved a WAIT_FOR_MESSAGE step (see `WorkflowExecutionStep.resolved_by`'s
        docstring). Kept separate from `mark_step_completed` — the ordinary
        executor-run path (SEND_DM, PUBLIC_REPLY, HIDE_COMMENT) has no
        `resolved_by` concept.
        """
        step.status = WorkflowExecutionStatus.COMPLETED
        step.finished_at = datetime.now(timezone.utc)
        step.resolved_by = resolved_by
        if step.started_at is not None:
            step.duration_ms = int((step.finished_at - step.started_at).total_seconds() * 1000)
        await self._session.flush()

    async def mark_step_failed(self, step: WorkflowExecutionStep, *, error: str) -> None:
        step.status = WorkflowExecutionStatus.FAILED
        step.finished_at = datetime.now(timezone.utc)
        step.last_error = error
        if step.started_at is not None:
            step.duration_ms = int((step.finished_at - step.started_at).total_seconds() * 1000)
        await self._session.flush()

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`. Steps must be
    # deleted before executions (`WorkflowExecutionStep.workflow_execution_id`
    # FKs to `WorkflowExecution`, no `ondelete=CASCADE`).
    # ------------------------------------------------------------------
    async def delete_steps_for_user(self, user_id: uuid.UUID) -> int:
        execution_ids = select(WorkflowExecution.id).where(WorkflowExecution.user_id == user_id)
        result = await self._session.execute(
            delete(WorkflowExecutionStep).where(WorkflowExecutionStep.workflow_execution_id.in_(execution_ids))
        )
        await self._session.flush()
        return result.rowcount or 0

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        result = await self._session.execute(delete(WorkflowExecution).where(WorkflowExecution.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0
