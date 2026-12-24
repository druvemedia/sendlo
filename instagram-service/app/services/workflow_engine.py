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
from app.core.free_tier import FREE_TIER_FEATURES
from app.repositories.workflow_execution_repository import WorkflowExecutionRepository
from app.services.follow_gate_prompter import FollowGatePrompter
from app.services.follow_gate_rate_limiter import FollowGateRateLimiter
from app.services.follow_verification import FollowVerificationService
from app.services.workflow_context import WorkflowContext
from sendlo_shared.entitlement import get_effective_features
from sendlo_shared.enums import FollowCheckStatus, StepType
from sendlo_shared.event_bus import (
    EventPublisher,
    FollowGateCheckedEvent,
    WorkflowCompletedEvent,
    WorkflowStepCompletedEvent,
    WorkflowStepFailedEvent,
    WorkflowStepStartedEvent,
)
from sendlo_shared.logging import get_logger
from sendlo_shared.logging.privacy import stored_error_text
from sendlo_shared.redis import RedisClient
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

# Follow to Get Link: every non-FOLLOWING FollowCheckStatus gets its own
# distinct structured-log event name (spec's own observability list) —
# never collapsed into one generic "failed" line, so CONSENT_REQUIRED's
# rate specifically (the signal this feature's staged rollout depends on
# — see FollowVerificationService's module docstring) stays visible.
_FOLLOW_CHECK_LOG_EVENTS = {
    FollowCheckStatus.NOT_FOLLOWING: "follow_verification_not_following",
    FollowCheckStatus.CONSENT_REQUIRED: "follow_verification_consent_required",
    FollowCheckStatus.RATE_LIMITED: "follow_verification_rate_limited",
    FollowCheckStatus.TEMPORARY_ERROR: "follow_verification_failed",
    FollowCheckStatus.UNKNOWN: "follow_verification_failed",
}


def _follow_gate_log_context(
    execution: WorkflowExecution, step: WorkflowExecutionStep, *, resolved_by: dict | None = None
) -> dict:
    context = {
        "workflow_execution_id": str(execution.id),
        "automation_id": str(execution.automation_id),
        "user_id": str(execution.user_id),
        "instagram_account_id": str(execution.instagram_account_id),
        "instagram_user_id": execution.recipient_id,
        "step_order": step.step_order,
        "attempt": step.attempts,
    }
    if resolved_by is not None and resolved_by.get("interaction_id") is not None:
        context["interaction_id"] = resolved_by["interaction_id"]
    return context


class WorkflowEngine:
    def __init__(
        self,
        *,
        execution_repo: WorkflowExecutionRepository,
        registry: dict,  # StepType -> StepExecutor
        event_publisher: EventPublisher,
        follow_verification: FollowVerificationService | None = None,
        follow_gate_prompter: FollowGatePrompter | None = None,
        follow_gate_rate_limiter: FollowGateRateLimiter | None = None,
        redis_client: RedisClient | None = None,
        follow_gate_default_max_retries: int = 5,
        follow_gate_default_timeout_hours: int = 24,
    ) -> None:
        self._executions = execution_repo
        self._registry = registry
        self._events = event_publisher
        # Follow to Get Link (FOLLOW_GATE step type) — all optional,
        # defaulting to None, matching this service's established
        # fail-open-on-missing-dependency convention (e.g. every executor's
        # own `redis_client: RedisClient | None = None`). A workflow can
        # never be PUBLISHED with a FOLLOW_GATE step unless automation-
        # service's own feature flag is on (see workflow_validation.py
        # there), so in a correctly configured deployment `_start_follow_gate`
        # should never actually be reached with these unset — if it is
        # (a config-drift bug, not a real user path), it fails the step
        # loudly rather than silently skipping verification.
        self._follow_verification = follow_verification
        self._follow_gate_prompter = follow_gate_prompter
        self._follow_gate_rate_limiter = follow_gate_rate_limiter
        self._redis = redis_client
        self._follow_gate_default_max_retries = follow_gate_default_max_retries
        self._follow_gate_default_timeout_hours = follow_gate_default_timeout_hours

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

        if step.step_type == StepType.FOLLOW_GATE:
            await self._start_follow_gate(execution, step)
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
            await self._fail_step(execution, step, error=stored_error_text(exc))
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

    async def _try_start_waiting(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, timeout_hours: float
    ) -> bool:
        """Shared conflict-check + WAITING transition for `WAIT_FOR_MESSAGE`
        and `FOLLOW_GATE` — both need "at most one WAITING execution per
        `(instagram_account_id, recipient_id)`" (an inbound reply/tap would
        otherwise be structurally ambiguous — which execution does it
        belong to?). This is a defense-in-depth backstop:
        `automation_matched_consumer`'s intake-time check should already
        have skipped a conflicting execution before it ever ran its first
        step — this only fires if a race slipped past that check. Marked
        SKIPPED, not FAILED (a business-policy decision, not a real failure
        — see `WorkflowExecutionStatus.SKIPPED`'s docstring).
        `WorkflowExecutionRepository`'s partial unique index is the hard
        backstop against two workers racing this same check simultaneously.

        Returns True if `execution` is now the WAITING one (caller should
        proceed); False if it was skipped (caller should just return —
        `_skip_step` has already been called).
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
            return False

        expires_at = utcnow() + timedelta(hours=timeout_hours)
        ok = await self._executions.try_mark_waiting(execution, step, expires_at=expires_at)
        if not ok:
            # The race the app-level check above couldn't catch (a second
            # worker won it in between). Same outcome as the check finding
            # a conflict up front.
            await self._skip_step(
                execution, step, reason="Another execution won the race to WAIT for this recipient"
            )
            return False
        return True

    async def _start_waiting(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        """WAIT_FOR_MESSAGE performs no Meta action of its own — it only
        pauses `execution` until `workflow_interaction_consumer` resumes it
        (a matching inbound message) or `sweep_expired_waits` fails it
        (timeout). Not dispatched through the executor registry.
        """
        timeout_hours = step.config.get("timeout_hours", DEFAULT_WAIT_FOR_MESSAGE_TIMEOUT_HOURS)
        if not await self._try_start_waiting(execution, step, timeout_hours=timeout_hours):
            return

        expires_at = step.interaction_expires_at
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
                "interaction_expires_at": expires_at.isoformat() if expires_at else None,
            },
        )

    async def _start_follow_gate(self, execution: WorkflowExecution, step: WorkflowExecutionStep) -> None:
        """`FOLLOW_GATE` performs a real Meta call (unlike `WAIT_FOR_MESSAGE`)
        but shares the same "pause an execution until an external event or
        timeout" shape — see `StepType.FOLLOW_GATE`'s docstring.

        Two-phase gate, entirely self-contained in this one step (a
        creator no longer chains a separate SEND_DM before it — that was
        the exact bug: an unrelated SEND_DM step completes unconditionally
        and instantly, so nothing ever paused between "click to confirm"
        and the real follow-gate prompt landing right after it):

          1. This method sends the creator-configured "click to confirm"
             access message (`send_confirm`, one Confirm button) and
             pauses (WAITING) — the actual "please follow" prompt is
             NEVER sent from here.
          2. The Confirm tap resumes via `resume_follow_gate` (same
             mechanism as the "I'm Following" tap — see that method): it
             performs a real, live follow check. Already following ->
             the gate is skipped entirely, the next step (the protected
             message) runs next. Not following -> *now*, and only now,
             the real follow-gate prompt (Visit Profile / I'm Following)
             is sent for the first time.

        Follow Gate / Phase 2: entitlement is re-checked live here, every
        time — not just once at workflow-publish time. A creator's plan can
        change after `automation.follow_gate_enabled` was already set (a
        downgrade, or an admin turning the feature off for their plan); the
        step's own config is never touched by that, only execution is
        blocked, and it re-checks live on the very next attempt, same as
        the existing usage-metric gates already do.
        """
        if self._redis is not None:
            features = await get_effective_features(
                self._redis, str(execution.user_id), free_tier_default=FREE_TIER_FEATURES
            )
            if not features.get("workflow", {}).get("follow_gate", False):
                await self._fail_follow_gate_unentitled(execution, step)
                return

        if self._follow_gate_prompter is None:
            await self._fail_step(
                execution, step,
                error="FOLLOW_GATE reached but instagram-service isn't configured for it (feature-flag/deployment drift)",
            )
            return

        logger.info("follow_gate.started", extra=_follow_gate_log_context(execution, step))

        timeout_hours = step.config.get("timeout_hours", self._follow_gate_default_timeout_hours)
        if not await self._try_start_waiting(execution, step, timeout_hours=timeout_hours):
            return

        try:
            await self._follow_gate_prompter.send_confirm(execution, step)
        except Exception as exc:  # noqa: BLE001 - any send failure fails the step, same as every executor
            await self._fail_step(execution, step, error=stored_error_text(exc))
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
        logger.info("follow_gate.confirm_sent", extra=_follow_gate_log_context(execution, step))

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

    async def resume_follow_gate(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, resolved_by: dict
    ) -> None:
        """Called by `workflow_interaction_consumer` when a postback tap
        resumes a WAITING `FOLLOW_GATE` step — for BOTH the Confirm tap
        (the very first tap, right after `_start_follow_gate`'s confirm
        message) and the later "I'm Following" tap. Both trigger the exact
        same thing: a real, live follow check. There is no code-level
        distinction between the two taps beyond `step.attempts` (`== 1`
        only on the very first WAITING transition — see
        `WorkflowExecutionRepository.try_mark_waiting`/`mark_step_waiting`
        — vs. `> 1` after `extend_waiting_step`'s own retry increment),
        used purely to decide WHICH message to send on a non-FOLLOWING
        result: the real follow-gate prompt (first time only) vs. a retry
        (every time after).

        Unlike `resume_from_message`, this does NOT unconditionally
        complete the step — only a real, awaited `FollowCheckStatus.
        FOLLOWING` result ever does, whether that happens on the Confirm
        tap (already following — the gate is skipped entirely) or a later
        "I'm Following" tap. See `FollowVerificationService`'s module
        docstring for why every other status takes a "can't proceed yet"
        branch instead (gate-prompt/retry if attempts remain, terminal
        fail otherwise) — this is the entire security property Follow to
        Get Link depends on (the product rule "never assume following",
        enforced structurally here, not by policy: there is no code path
        from a forged/replayed postback payload straight to content
        delivery, only from a `FOLLOWING` result this method itself
        awaited — the "I'm Following" button is a *request* to verify, not
        proof of anything).
        """
        if self._follow_verification is None or self._follow_gate_prompter is None:
            await self._fail_step(
                execution, step,
                error="FOLLOW_GATE reached but instagram-service isn't configured for it (feature-flag/deployment drift)",
            )
            return

        # A tap (Confirm or "I'm Following") is itself a real, user-
        # initiated interaction — exactly the same "a button tap counts
        # the same as a typed reply" reasoning `resume_from_message`
        # already applies unconditionally. Marked here, once, before any
        # send this method might make below: `send_prompt`/`send_retry`
        # (the NOT_FOLLOWING branch) must use the Send API
        # (`send_message_now`), never a second Private Reply against the
        # same `comment_id` that `send_confirm` already used — Meta
        # permits only one Private Reply per comment. `mark_conversation_
        # opened` is idempotent (unconditional flag set + flush), so
        # calling it here unconditionally - even ahead of the idempotency-
        # claim/rate-limit checks below, which may still end this call
        # early without a send - is harmless and correct either way.
        await self._executions.mark_conversation_opened(execution)

        # Idempotency: two distinct rapid taps (different event_ids, e.g. a
        # flaky client double-firing) on the same WAITING step must only
        # ever trigger one verification call and one send — see the gate
        # module's own "don't double-charge attempts/retries" reasoning,
        # applied here to Meta API calls/sends rather than plan quota.
        # Covers a duplicate Confirm tap and a duplicate I'm Following tap
        # identically - the claim is scoped to the step, not to which tap.
        claim_key = f"follow_gate_claim:{step.id}"
        if self._redis is not None and not await self._redis.acquire_idempotency_lock(claim_key, ttl_seconds=15):
            logger.info(
                "follow_gate.duplicate_interaction_dropped",
                extra=_follow_gate_log_context(execution, step, resolved_by=resolved_by),
            )
            return

        # attempts == 1 only on the very first WAITING transition (the
        # confirm message just sent by _start_follow_gate) - this IS the
        # Confirm tap being resolved. Captured before extend_waiting_step
        # (below) can bump it, and before this check ever runs.
        is_confirm_tap = step.attempts == 1
        if is_confirm_tap:
            logger.info(
                "follow_gate.confirmed", extra=_follow_gate_log_context(execution, step, resolved_by=resolved_by)
            )

        if self._follow_gate_rate_limiter is not None and await self._follow_gate_rate_limiter.is_rate_limited(
            instagram_account_id=execution.instagram_account_id, recipient_id=execution.recipient_id
        ):
            logger.warning("follow_verification_rate_limited", extra=_follow_gate_log_context(execution, step))
            if self._redis is not None:
                await self._redis.release_idempotency_lock(claim_key)
            return  # no send - avoid amplifying a hammering scenario; step stays WAITING

        logger.info(
            "follow_gate.check" if is_confirm_tap else "follow_gate.verification_started",
            extra=_follow_gate_log_context(execution, step, resolved_by=resolved_by),
        )
        result = await self._follow_verification.check(
            instagram_account_id=execution.instagram_account_id, recipient_id=execution.recipient_id
        )
        await self._events.publish(
            FollowGateCheckedEvent(
                workflow_execution_id=str(execution.id),
                automation_id=str(execution.automation_id),
                user_id=str(execution.user_id),
                instagram_account_id=str(execution.instagram_account_id),
                recipient_id=execution.recipient_id,
                step_order=step.step_order,
                attempt=step.attempts,
                status=result.status.value,
            )
        )

        if result.status == FollowCheckStatus.FOLLOWING:
            logger.info(
                "follow_gate.already_following" if is_confirm_tap else "follow_gate.verification_succeeded",
                extra=_follow_gate_log_context(execution, step),
            )
            # "gate passed" -> the very next step (the link-delivery
            # SEND_DM, by authoring convention) will deliver; logged here
            # rather than correlated with that step's own later completion,
            # which would need extra plumbing this simplification avoids.
            logger.info("follow_gate.content_delivered", extra=_follow_gate_log_context(execution, step))
            # conversation_open already set unconditionally at the top of
            # this method - no need to set it again here.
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
            logger.info("follow_gate.execution_resumed", extra=_follow_gate_log_context(execution, step))
            logger.info("follow_gate.execution_completed", extra=_follow_gate_log_context(execution, step))
            # Claim left to expire (TTL 15s) rather than released — the
            # step is now terminal-complete, nothing left to retry.
            return

        logger.info(_FOLLOW_CHECK_LOG_EVENTS[result.status], extra=_follow_gate_log_context(execution, step))
        if not is_confirm_tap:
            logger.info("follow_gate.verification_failed", extra=_follow_gate_log_context(execution, step))
        if self._redis is not None:
            await self._redis.release_idempotency_lock(claim_key)

        max_retries = step.config.get("max_retries", self._follow_gate_default_max_retries)
        if step.attempts >= max_retries:
            await self._give_up_on_follow_gate(execution, step, last_status=result.status)
            return

        timeout_hours = step.config.get("timeout_hours", self._follow_gate_default_timeout_hours)
        await self._executions.extend_waiting_step(step, expires_at=utcnow() + timedelta(hours=timeout_hours))
        try:
            if result.status == FollowCheckStatus.NOT_FOLLOWING:
                if is_confirm_tap:
                    # Not following, discovered on the Confirm-triggered
                    # check - the real follow-gate prompt (Visit Profile /
                    # I'm Following) is sent for the very first time here,
                    # never before now.
                    logger.info("follow_gate.required", extra=_follow_gate_log_context(execution, step))
                    await self._follow_gate_prompter.send_prompt(execution, step)
                else:
                    await self._follow_gate_prompter.send_retry(execution, step)
            else:
                await self._follow_gate_prompter.send_unavailable(execution, step)
        except Exception as exc:  # noqa: BLE001 - any send failure fails the step, same as every executor
            await self._fail_step(execution, step, error=stored_error_text(exc))

    async def _fail_follow_gate_unentitled(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep
    ) -> None:
        """Follow Gate / Phase 2: the creator's current plan doesn't entitle
        them to Follow Gate (they never were, or a downgrade/admin change
        took it away since the workflow was published). No prompt is ever
        sent — unlike `_give_up_on_follow_gate` (which sends an "unavailable"
        DM after real verification attempts were made), there's nothing to
        tell the fan here since nothing was ever offered to them. Deliberately
        does NOT touch `automation.follow_gate_enabled` or this step's own
        config — only this one execution is blocked; the next one re-checks
        entitlement live and proceeds normally if it's since been restored.
        """
        await self._fail_step(
            execution, step, error="Follow Gate is no longer available on the creator's current plan"
        )
        logger.info("follow_verification_unavailable", extra=_follow_gate_log_context(execution, step))

    async def _give_up_on_follow_gate(
        self, execution: WorkflowExecution, step: WorkflowExecutionStep, *, last_status: FollowCheckStatus
    ) -> None:
        try:
            await self._follow_gate_prompter.send_unavailable(execution, step)
        except Exception as exc:  # noqa: BLE001 - best-effort; the real terminal reason is last_status, not this send
            logger.warning(
                "follow_gate.unavailable_message_send_failed",
                extra={**_follow_gate_log_context(execution, step), "error": stored_error_text(exc)},
            )
        await self._fail_step(
            execution, step,
            error=f"Follow verification did not succeed after {step.attempts} attempt(s) (last status: {last_status.value})",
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
