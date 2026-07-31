"""Pure orchestration: find the next runnable step, mark it running, hand
it to the registered `StepExecutor`, update state, emit events, finish.
Nothing Instagram-specific lives here beyond the concrete `WorkflowContext`
it builds — the actual "how do I send a DM" logic lives entirely in each
executor (`SendDMExecutor`, etc), composed via `StepExecutor`'s generic
protocol.

Milestone 4, Checkpoint 4.2 scope, deliberately: `advance()` processes
*exactly one* step per call — no internal looping (that's `workflow_worker`'s
job, Checkpoint 4.4) and no retry/backoff scheduling (a step failure is
immediately terminal — the execution fails). Retry policy is explicitly
future work, not part of this milestone.
"""

from datetime import timedelta

from app.models.enums import WorkflowExecutionStatus
from app.models.workflow_execution import WorkflowExecution
from app.models.workflow_execution_step import WorkflowExecutionStep
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.workflow_context import WorkflowContext
from sendlo_shared.enums import StepType
from sendlo_shared.event_bus import (
    EventPublisher,
    WorkflowCompletedEvent,
    WorkflowStepCompletedEvent,
    WorkflowStepFailedEvent,
    WorkflowStepStartedEvent,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow
from sendlo_shared.workflow import StepExecutor

logger = get_logger("instagram-service.workflow_engine")

_TERMINAL_STATUSES = {
    WorkflowExecutionStatus.COMPLETED,
    WorkflowExecutionStatus.FAILED,
    WorkflowExecutionStatus.SKIPPED,
}

# Applied when a WAIT_FOR_MESSAGE step's own `config` doesn't set
# `timeout_hours` — a generous default (a fan may not reply same-day)
# rather than a short one that fails executions needlessly.
DEFAULT_WAIT_FOR_MESSAGE_TIMEOUT_HOURS = 24


class WorkflowEngine:
    def __init__(
        self,
        *,
        execution_repo: WorkflowExecutionRepository,
        registry: dict,  # StepType -> StepExecutor
        event_publisher: EventPublisher,
    ) -> None:
        self._executions = execution_repo
        self._registry = registry
        self._events = event_publisher

    async def advance(self, execution: WorkflowExecution) -> None:
        """Advance `execution` by exactly one step. A no-op if it's already
        in a terminal state (defensive — `workflow_worker`'s polling query
        shouldn't hand this a terminal execution in the first place).
        """
        if execution.status in _TERMINAL_STATUSES:
            return

        step = await self._executions.get_next_pending_step(execution.id)
        if step is None:
            await self._executions.mark_execution_completed(execution)
            await self._events.publish(self._completed_event(execution, status="COMPLETED"))
            logger.info(
                "workflow_execution.completed",
                extra={"workflow_execution_id": str(execution.id)},
            )
            return

        await self._executions.mark_execution_running(execution)

        if step.step_type == StepType.WAIT_FOR_MESSAGE:
            await self._start_waiting(execution, step)
            return

        await self._executions.mark_step_running(step)
        await self._events.publish(
            WorkflowStepStartedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                workflow_id=str(execution.workflow_id),
                workflow_version=execution.workflow_version,
                step_order=step.step_order,
                step_type=step.step_type.value,
            )
        )

        executor: StepExecutor | None = self._registry.get(step.step_type)
        if executor is None:
            await self._fail_step(
                execution, step, error=f"No executor registered for step_type={step.step_type.value}"
            )
            return

        context = WorkflowContext(execution=execution)
        try:
            await executor.execute(context, step)
        except Exception as exc:  # noqa: BLE001 - any executor failure fails the step, deliberately broad
            await self._fail_step(execution, step, error=str(exc))
            return

        await self._executions.mark_step_completed(step)
        await self._events.publish(
            WorkflowStepCompletedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                workflow_id=str(execution.workflow_id),
                workflow_version=execution.workflow_version,
                step_order=step.step_order,
                step_type=step.step_type.value,
                duration_ms=step.duration_ms,
            )
        )
        logger.info(
            "workflow_step.completed",
            extra={"workflow_execution_id": str(execution.id), "step_order": step.step_order},
        )

    async def _start_waiting(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        """WAIT_FOR_MESSAGE performs no Meta action of its own — it only
        pauses `execution` until `workflow_interaction_consumer` resumes it
        (a matching inbound message) or `sweep_expired_waits` fails it
        (timeout). Not dispatched through the executor registry.

        At most one WAITING execution is allowed per
        `(instagram_account_id, recipient_id)` — with two, an inbound reply
        would be structurally ambiguous (which execution does "READY" belong
        to?). This is a defense-in-depth backstop: `automation_matched_consumer`'s
        intake-time check should already have skipped a conflicting execution
        before it ever ran its own SEND_DM (see that module) — this only
        fires if a race slipped past that check. Marked SKIPPED, not FAILED
        (a business-policy decision, not a real failure — see
        `WorkflowExecutionStatus.SKIPPED`'s docstring, added after a live
        test showed the old FAILED-based rejection was indistinguishable
        from a genuine bug). `WorkflowExecutionRepository`'s partial unique
        index is the hard backstop against two workers racing this same
        check simultaneously.
        """
        conflicting = await self._executions.get_waiting_execution(
            instagram_account_id=execution.instagram_account_id, sender_id=execution.recipient_id
        )
        if conflicting is not None and conflicting.id != execution.id:
            await self._skip_step(
                execution,
                step,
                reason=(
                    "Another execution is already WAITING for a reply from this "
                    f"recipient (workflow_execution_id={conflicting.id})"
                ),
            )
            return

        timeout_hours = step.config.get("timeout_hours", DEFAULT_WAIT_FOR_MESSAGE_TIMEOUT_HOURS)
        expires_at = utcnow() + timedelta(hours=timeout_hours)

        ok = await self._executions.try_mark_waiting(execution, step, expires_at=expires_at)
        if not ok:
            # The race the app-level check above couldn't catch (a second
            # worker won it in between). Same outcome as the check finding
            # a conflict up front.
            await self._skip_step(
                execution, step, reason="Another execution won the race to WAIT for this recipient"
            )
            return
        await self._events.publish(
            WorkflowStepStartedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                workflow_id=str(execution.workflow_id),
                workflow_version=execution.workflow_version,
                step_order=step.step_order,
                step_type=step.step_type.value,
            )
        )
        logger.info(
            "workflow_execution.waiting",
            extra={
                "workflow_execution_id": str(execution.id),
                "step_order": step.step_order,
                "interaction_expires_at": expires_at.isoformat(),
            },
        )

    async def resume_from_message(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, resolved_by: dict
    ) -> None:
        """Called by `workflow_interaction_consumer` when an inbound
        message or button tap resolves a WAITING WAIT_FOR_MESSAGE step
        (name kept as-is — see the shared-lib `InteractionType` discussion
        for why this wasn't renamed to "resume_from_interaction" purely for
        terminology consistency; it's already shipped, live-tested code).
        Completes the step and returns the execution to IN_PROGRESS; the
        next `workflow_worker` poll pass advances it to whatever step
        follows — this method does not itself run that next step.

        `resolved_by` is a snapshot of the `InteractionSignal` that
        resumed this step (see `WorkflowExecutionStep.resolved_by`'s
        docstring) — stored verbatim, not interpreted here.

        Marks `conversation_open` before completing the step — a real
        conversation now exists with this recipient (a button tap counts
        the same as a typed reply here — both are user-initiated), so any
        SEND_DM step that runs after this point must use the Send API, not
        Private Reply (see `WorkflowExecution.conversation_open`'s docstring).
        """
        await self._executions.mark_conversation_opened(execution)
        await self._executions.mark_step_completed_with_resolution(step, resolved_by=resolved_by)
        await self._executions.mark_execution_resumed(execution)
        await self._events.publish(
            WorkflowStepCompletedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                workflow_id=str(execution.workflow_id),
                workflow_version=execution.workflow_version,
                step_order=step.step_order,
                step_type=step.step_type.value,
                duration_ms=step.duration_ms,
            )
        )
        logger.info(
            "workflow_step.resumed_from_message",
            extra={"workflow_execution_id": str(execution.id), "step_order": step.step_order},
        )

    async def sweep_expired_waits(self, *, limit: int = 100) -> int:
        """Fails every WAITING step whose `interaction_expires_at` deadline
        has passed with no matching inbound message. Called each
        `workflow_worker` pass alongside the normal `advance()` loop.
        """
        expired = await self._executions.list_expired_waits(limit=limit)
        for execution, step in expired:
            await self._fail_step(execution, step, error="WAIT_FOR_MESSAGE timed out")
        return len(expired)

    async def _fail_step(self, execution: WorkflowExecution, step, *, error: str) -> None:
        await self._executions.mark_step_failed(step, error=error)
        await self._executions.mark_execution_failed(execution)
        await self._events.publish(
            WorkflowStepFailedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                workflow_id=str(execution.workflow_id),
                workflow_version=execution.workflow_version,
                step_order=step.step_order,
                step_type=step.step_type.value,
                error_message=error,
                attempts=step.attempts,
                will_retry=False,  # no retry policy yet — see module docstring
            )
        )
        await self._events.publish(self._completed_event(execution, status="FAILED"))
        logger.error(
            "workflow_step.failed",
            extra={"workflow_execution_id": str(execution.id), "step_order": step.step_order, "error": error},
        )

    async def _skip_step(self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, reason: str) -> None:
        """A deliberate non-execution (business-policy decision), not a
        failure — see `WorkflowExecutionStatus.SKIPPED`'s docstring. No
        `WorkflowStepFailedEvent` here: that event's `will_retry`/
        `error_message` shape reads as "something broke," which this isn't.
        """
        await self._executions.mark_step_skipped(step, reason=reason)
        await self._executions.mark_execution_skipped(execution)
        await self._events.publish(self._completed_event(execution, status="SKIPPED"))
        logger.info(
            "workflow_step.skipped",
            extra={"workflow_execution_id": str(execution.id), "step_order": step.step_order, "reason": reason},
        )

    def _completed_event(self, execution: WorkflowExecution, *, status: str) -> WorkflowCompletedEvent:
        return WorkflowCompletedEvent(
            workflow_execution_id=str(execution.id),
            automation_id=str(execution.automation_id),
            user_id=str(execution.user_id),
            workflow_id=str(execution.workflow_id),
            workflow_version=execution.workflow_version,
            status=status,
            completed_at=execution.completed_at,
        )
