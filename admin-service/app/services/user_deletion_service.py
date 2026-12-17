"""Orchestrates the manual cross-service user hard-delete saga
(`POST /admin/users/{id}/hard-delete`, operation type `USER_HARD_DELETE`;
Super Admin Control Plane project, Part C1/H5 of
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`).

This is deliberately NOT a distributed transaction — no such thing exists
across independently-owned services with no shared database. It is a saga:
each owning service's purge route is called in turn, its outcome recorded
as a `DeletionOperationStep`.

H1 (2026-11-24) — what changed and why:

* **One plan for both deletion paths.** The steps, their ordering rules and
  their purge calls come from `app/services/deletion_plan.py`, which takes
  them from the self-service account-deletion worker's `STEP_PLAN` /
  `DEPENDS_ON`. The former 6-step `_SERVICE_ORDER` (it never ran
  gmb-service, webhook-service, review-service, usage-service, Razorpay
  cancellation or analytics-service) is gone.
* **Enforcement first (H-2).** Before an operation is created, and before
  every retry, every service that gates outbound actions on the
  account-restriction snapshot must report enforcement enabled and ready
  (`RestrictionGuard.preflight`). Otherwise nothing happens (409 / 503).
* **Lock, then propagation.** Step `auth-service:deletion-lock` sets the same
  `deletion_requested_at` restriction a self-service request sets and revokes
  all sessions. Step `account-restrictions:propagation` then waits until no
  process can still use a snapshot from before the lock (about 75 s by
  default, AD-06) and requires every gated service to report the user
  RESTRICTED. Every cleanup step depends on both.
* **Identity last, and only when everything else is COMPLETED.** A failed
  step leaves the identity step BLOCKED, the account locked and the operation
  PARTIALLY_FAILED; `retry_step` resumes it. Before H1 the identity was
  deleted even when earlier steps had failed. auth-service then keeps the
  deleted id restricted for a bounded window (tombstone, H-1).
* **One runner per operation (M-1).** `start` creates the operation already
  claimed; `retry_step` must take the claim (atomic, DB clock) and is refused
  (409) while another request holds it, or while another operation for the
  same user is being run. The claim is renewed before every step; a runner
  that lost it stops without touching anything else. Every gating decision
  reads step statuses fresh from the database.
* A step whose prerequisites are not COMPLETED is BLOCKED (never attempted).
  A FAILED step is re-run only by an explicit `retry_step`; a successful
  retry then runs every step it was blocking, identity included.
* Every step row is created up front, so every step can be retried.

Every purge endpoint is idempotent (a repeat call is a safe no-op), so a
retry — including one after a lost response — never deletes or revokes
twice.

`action_id` is generated once per operation and threaded through every
downstream call (`X-Admin-Action-ID`) AND every step retry (Part H6).
"""

import uuid
from datetime import timedelta
from typing import Awaitable, Callable

from app.clients.auth_service_client import AuthServiceClient
from app.models.deletion_operation import (
    OPERATION_COMPLETED,
    OPERATION_PARTIALLY_FAILED,
    STEP_BLOCKED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_IN_PROGRESS,
    TYPE_ACCOUNT_DELETION_REQUEST,
    DeletionOperation,
    DeletionOperationStep,
)
from app.repositories.account_deletion_operation_repository import AccountDeletionOperationRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.deletion_operation_repository import DeletionOperationRepository
from app.services.account_deletion_worker_service import DEPENDS_ON, FINAL_STEP
from app.services.deletion_plan import (
    ADMIN_LOCK_STEP,
    ADMIN_PROPAGATION_STEP,
    ADMIN_STEP_PLAN,
    RestrictionGuard,
    admin_dependencies_met,
)
from sendlo_shared.exceptions import AppException, ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("admin-service.user_deletion_service")

_OPERATION_TYPE = "USER_HARD_DELETE"
#: Error code on a step that was not attempted because a prerequisite is not COMPLETED.
PREREQUISITES_INCOMPLETE = "PREREQUISITES_INCOMPLETE"
#: A second start is refused while an operation for the same user is IN_PROGRESS and younger than this. Older ones
#: are treated as abandoned (e.g. a crashed request) so they can't block the user forever; their steps stay
#: retryable either way.
IN_PROGRESS_GUARD = timedelta(hours=1)
#: M-1: how long a runner's claim survives without renewal. Renewed before every step, so it only has to outlast
#: one step (the longest is gmb-service's 120 s purge, or the propagation wait, ≤ 120 s).
CLAIM_LEASE_SECONDS = 900
_CLAIMED_BY = "admin-api"


class _ClaimLost(Exception):
    """Our claim expired and another runner took the operation over: stop, touch nothing else."""


class UserDeletionService:
    def __init__(
        self,
        *,
        operation_repo: DeletionOperationRepository,
        audit_log_repo: AuditLogRepository,
        auth_client: AuthServiceClient,
        purge_clients: dict[str, Callable[..., Awaitable[dict]]],
        restriction_guard: RestrictionGuard,
    ) -> None:
        self._operations = operation_repo
        self._audit_log = audit_log_repo
        self._auth_client = auth_client
        self._guard = restriction_guard
        self._plan = ADMIN_STEP_PLAN
        # The propagation step is executed by the guard, every other step by its purge call.
        missing = [step for step in self._plan if step != ADMIN_PROPAGATION_STEP and step not in purge_clients]
        if missing:
            # Fail at construction rather than silently skipping a required step.
            raise ValueError(f"No purge client for deletion steps: {missing}")
        self._clients = purge_clients

    async def ensure_no_open_deletion_request(self, *, user_id: uuid.UUID, admin_id: uuid.UUID) -> None:
        """Sendlo V1.1 (final audit §4.8 R7): guard for the MANUAL
        `POST /admin/users/{id}/hard-delete` entry point. A user with an open
        account deletion request (PENDING / APPROVED / DELETING) is owned by
        that request's lifecycle — a manual hard delete must neither cut the
        user's 7-day cancellation window short nor race the deletion worker.

        Must run BEFORE `start()`. Fails closed — if auth-service can't
        answer, the exception propagates and nothing is deleted. (The lock
        step re-checks this inside auth-service.) Kept separate from
        `start()` so the V1.1.2 deletion worker can run the saga for its own
        DELETING request."""
        action_id = str(uuid.uuid4())
        open_request = await self._auth_client.get_open_deletion_request_for_user(
            admin_user_id=str(admin_id), action_id=action_id, user_id=str(user_id)
        )
        if open_request is None:
            return
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="user.hard_delete_refused",
            target_type="user",
            target_id=str(user_id),
            payload={
                "action_id": action_id,
                "reason": "open_account_deletion_request",
                "deletion_request_id": open_request.get("id"),
                "deletion_request_status": open_request.get("status"),
            },
        )
        raise ConflictException(
            f"User has an open account deletion request ({open_request.get('status')}); "
            "permanent deletion is handled by that request's lifecycle"
        )

    async def _require_enforcement(self, *, user_id: str, admin_id: uuid.UUID, action_id: str,
                                   operation_id: str | None = None) -> None:
        """H-2: refuse (audited) unless every gated service's restriction enforcement is enabled and ready."""
        try:
            await self._guard.preflight(admin_user_id=str(admin_id), action_id=action_id)
        except AppException as exc:
            await self._audit_log.record(
                admin_user_id=admin_id,
                action="user.hard_delete_refused",
                target_type="user",
                target_id=user_id,
                payload={"action_id": action_id, "reason": exc.error_code, "operation_id": operation_id},
            )
            raise

    async def start(self, *, user_id: uuid.UUID, admin_id: uuid.UUID, reason: str) -> DeletionOperation:
        if not reason or not reason.strip():
            raise ValidationException(
                "A reason is required to hard-delete a user", errors=[{"field": "reason", "message": "required"}]
            )

        action_id = str(uuid.uuid4())
        await self._require_enforcement(user_id=str(user_id), admin_id=admin_id, action_id=action_id)
        token = uuid.uuid4()
        operation = await self._create_operation(
            user_id=user_id, admin_id=admin_id, reason=reason, action_id=action_id, token=token
        )
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="user.hard_delete_started",
            target_type="user",
            target_id=str(user_id),
            payload={"operation_id": str(operation.id), "action_id": action_id, "reason": reason},
        )
        try:
            # Every step row exists from the start (in plan order), so every step is visible and retryable even
            # when an earlier one fails.
            for service in self._plan:
                await self._operations.create_step(operation_id=operation.id, service=service)
            await self._advance(operation=operation, user_id=user_id, admin_id=admin_id, token=token)
            await self._finalize(operation, token=token)
        except _ClaimLost:
            logger.warning("user_deletion_service.claim_lost", extra={"operation_id": str(operation.id)})
            return operation
        finally:
            await self._operations.release_claim(operation_id=operation.id, token=token)
        return operation

    async def _create_operation(
        self, *, user_id: uuid.UUID, admin_id: uuid.UUID, reason: str, action_id: str, token: uuid.UUID
    ) -> DeletionOperation:
        """Serialised per user: the advisory lock is held until `create_operation` commits, so of two concurrent
        starts the second always sees the first's IN_PROGRESS operation and is refused. The new operation is
        created already claimed by this request (M-1)."""
        target = str(user_id)
        await self._operations.lock_target(type=_OPERATION_TYPE, target_id=target)
        running = await self._operations.get_in_progress_for_target(
            type=_OPERATION_TYPE, target_id=target, started_after=utcnow() - IN_PROGRESS_GUARD
        )
        if running is None:
            running = await self._operations.get_live_claimed_for_target(
                type=_OPERATION_TYPE, target_id=target, lease_seconds=CLAIM_LEASE_SECONDS
            )
        if running is not None:
            running_id = running.id
            await self._operations.session.rollback()  # release the advisory lock
            raise ConflictException(
                f"A hard delete for this user is already in progress (operation {running_id}); "
                "follow that operation and retry its failed steps instead of starting another"
            )
        return await self._operations.create_operation(
            type=_OPERATION_TYPE,
            target_id=target,
            initiated_by_admin_id=admin_id,
            reason=reason,
            action_id=action_id,
            started_at=utcnow(),
            claim_token=token,
            claimed_by=_CLAIMED_BY,
        )

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    async def _fresh_steps(self, operation_id: uuid.UUID) -> dict[str, DeletionOperationStep]:
        return {s.service: s for s in await self._operations.list_steps(operation_id, fresh=True)}

    async def _advance(
        self, *, operation: DeletionOperation, user_id: uuid.UUID, admin_id: uuid.UUID, token: uuid.UUID
    ) -> None:
        """Run, in plan order, every not-yet-completed step whose prerequisites are COMPLETED; mark the others
        BLOCKED. FAILED steps are left for an explicit `retry_step` (never retried silently). Statuses are
        re-read from the database before every decision."""
        for name in self._plan:
            steps = await self._fresh_steps(operation.id)
            step = steps.get(name)
            if step is None or step.status in (STEP_COMPLETED, STEP_FAILED):
                continue
            statuses = {s.service: s.status for s in steps.values()}
            if admin_dependencies_met(name, statuses):
                await self._run_step(operation=operation, step=step, user_id=user_id, admin_id=admin_id, token=token)
            else:
                await self._mark_blocked(operation=operation, step=step, statuses=statuses, user_id=user_id,
                                         admin_id=admin_id)

    def _unmet(self, name: str, statuses: dict[str, str]) -> list[str]:
        if name == FINAL_STEP:
            required = [s for s in self._plan if s != FINAL_STEP]
        elif name == ADMIN_LOCK_STEP:
            required = []
        elif name == ADMIN_PROPAGATION_STEP:
            required = [ADMIN_LOCK_STEP]
        else:
            required = [ADMIN_LOCK_STEP, ADMIN_PROPAGATION_STEP, *DEPENDS_ON.get(name, ())]
        return [s for s in required if statuses.get(s) != STEP_COMPLETED]

    async def _mark_blocked(
        self, *, operation: DeletionOperation, step: DeletionOperationStep, statuses: dict[str, str],
        user_id: uuid.UUID, admin_id: uuid.UUID,
    ) -> None:
        unmet = self._unmet(step.service, statuses)
        message = "Not attempted: waiting for " + ", ".join(unmet)
        if step.status == STEP_BLOCKED and step.error == message:
            return
        step.status = STEP_BLOCKED
        step.error = message
        step.error_code = PREREQUISITES_INCOMPLETE
        await self._operations.save(step)
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="user.hard_delete_step_blocked",
            target_type="user",
            target_id=str(user_id),
            payload={
                "operation_id": str(operation.id), "action_id": operation.action_id,
                "service": step.service, "waiting_for": unmet,
            },
        )

    async def _call_step(self, *, operation: DeletionOperation, step: DeletionOperationStep, user_id: uuid.UUID,
                         admin_id: uuid.UUID) -> dict:
        if step.service == ADMIN_PROPAGATION_STEP:
            lock = (await self._fresh_steps(operation.id)).get(ADMIN_LOCK_STEP)
            lock_result = (lock.result or {}) if lock is not None else {}
            data = await self._guard.propagate(
                admin_user_id=str(admin_id), action_id=operation.action_id, user_id=str(user_id),
                locked_at=lock.completed_at if lock is not None else None,
                identity_present=lock_result.get("user_found", True) is not False,
            )
            return {"data": data}
        call = self._clients[step.service]
        return await call(admin_user_id=str(admin_id), action_id=operation.action_id, user_id=str(user_id))

    async def _run_step(
        self, *, operation: DeletionOperation, step: DeletionOperationStep, user_id: uuid.UUID, admin_id: uuid.UUID,
        token: uuid.UUID,
    ) -> None:
        # M-1: nothing runs unless we still hold the operation.
        if not await self._operations.renew_claim(operation_id=operation.id, token=token):
            raise _ClaimLost()
        step.status = STEP_IN_PROGRESS
        step.attempted_at = utcnow()
        step.attempts = (step.attempts or 0) + 1
        await self._operations.save(step)

        try:
            result = await self._call_step(operation=operation, step=step, user_id=user_id, admin_id=admin_id)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded as FAILED, never as success
            if isinstance(exc, AppException):
                error, error_code, status_code = exc.message, exc.error_code, exc.status_code
            else:
                # Not an AppException: a bug or an unexpected client error. Record the class only (no message text,
                # which could carry downstream data) and keep the saga state consistent.
                error, error_code, status_code = f"Unexpected error ({type(exc).__name__})", "UNEXPECTED_ERROR", None
            step.status = STEP_FAILED
            step.error = error
            step.error_code = error_code[:50]
            step.completed_at = utcnow()
            await self._operations.save(step)
            logger.warning(
                "user_deletion_service.step_failed",
                extra={
                    "operation_id": str(operation.id),
                    "correlation_id": operation.action_id,
                    # NOT "service" — `RequestContextFilter` unconditionally
                    # overwrites that key with the emitting service's own
                    # name ("admin-service") on every log record, silently
                    # discarding whatever we set here.
                    "target_service": step.service,
                    "step_id": str(step.id),
                    "error_code": error_code,
                    "status_code": status_code,
                },
            )
            await self._audit_log.record(
                admin_user_id=admin_id,
                action="user.hard_delete_step_failed",
                target_type="user",
                target_id=str(user_id),
                payload={
                    "operation_id": str(operation.id), "action_id": operation.action_id,
                    "service": step.service, "success": False, "error": error,
                },
            )
            return

        step.status = STEP_COMPLETED
        step.completed_at = utcnow()
        step.result = (result or {}).get("data")
        # Gate 9 live-verification finding: a retry that now succeeds must
        # clear the PREVIOUS attempt's `error` — otherwise a COMPLETED step
        # still shows a stale failure message.
        step.error = None
        step.error_code = None
        await self._operations.save(step)
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="user.hard_delete_step_completed",
            target_type="user",
            target_id=str(user_id),
            payload={
                "operation_id": str(operation.id), "action_id": operation.action_id,
                "service": step.service, "success": True,
            },
        )

    async def _finalize(self, operation: DeletionOperation, *, token: uuid.UUID) -> None:
        """COMPLETED only if EVERY step of the current plan exists and is COMPLETED (an operation created under an
        older, shorter plan can therefore never be reported complete); otherwise PARTIALLY_FAILED. Written only by
        the runner that still holds the operation."""
        if not await self._operations.renew_claim(operation_id=operation.id, token=token):
            raise _ClaimLost()
        statuses = {s.service: s.status for s in (await self._fresh_steps(operation.id)).values()}
        all_completed = all(statuses.get(name) == STEP_COMPLETED for name in self._plan)
        await self._operations.session.refresh(operation)
        operation.status = OPERATION_COMPLETED if all_completed else OPERATION_PARTIALLY_FAILED
        operation.completed_at = utcnow()
        await self._operations.save(operation)
        await self._audit_log.record(
            admin_user_id=operation.initiated_by_admin_id,
            action="user.hard_delete_completed",
            target_type="user",
            target_id=operation.target_id,
            payload={"operation_id": str(operation.id), "action_id": operation.action_id, "status": operation.status},
        )

    # ------------------------------------------------------------------
    # Worker-driven operations (unchanged)
    # ------------------------------------------------------------------
    async def _rearm_worker_step(
        self, *, operation: DeletionOperation, service: str, admin_id: uuid.UUID
    ) -> DeletionOperationStep:
        step = await self._operations.get_step(operation.id, service)
        if step is None:
            raise NotFoundException(f"No '{service}' step exists for this operation")
        if step.status == STEP_COMPLETED:
            return step  # idempotent: nothing to redo
        if step.status == STEP_BLOCKED:
            raise ConflictException(
                f"The '{service}' step is blocked on cleanup that is not implemented yet; retrying cannot help"
            )
        repo = AccountDeletionOperationRepository(self._operations.session)
        prior = await repo.rearm_step(operation_id=operation.id, service=service)
        if prior is None:
            raise ConflictException(f"The '{service}' step is {step.status}; only DEAD or FAILED steps can be re-armed")
        await self._operations.session.commit()
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="account_deletion.step_rearmed",
            target_type="deletion_operation",
            target_id=str(operation.id),
            payload={"service": service, "prior_status": prior, "deletion_request_id": operation.deletion_request_id},
        )
        await self._operations.session.refresh(step)
        return step

    # ------------------------------------------------------------------
    # Reads and retries
    # ------------------------------------------------------------------
    async def get_operation(self, operation_id: uuid.UUID) -> tuple[DeletionOperation, list[DeletionOperationStep]]:
        operation = await self._operations.get_operation(operation_id)
        if operation is None:
            raise NotFoundException("Deletion operation not found")
        await self._operations.session.refresh(operation)
        steps = await self._operations.list_steps(operation_id, fresh=True)
        if operation.type == _OPERATION_TYPE:
            order = {name: i for i, name in enumerate(self._plan)}
            steps.sort(key=lambda s: order.get(s.service, len(order)))
        return operation, steps

    async def _claim_for_retry(self, *, operation: DeletionOperation, token: uuid.UUID) -> None:
        """M-1: take the operation for this retry, or refuse. Serialised per user (same advisory lock as `start`),
        so a retry can't overlap a start or a retry of ANY operation for the same user."""
        await self._operations.lock_target(type=_OPERATION_TYPE, target_id=operation.target_id)
        other = await self._operations.get_live_claimed_for_target(
            type=_OPERATION_TYPE, target_id=operation.target_id, exclude_id=operation.id,
            lease_seconds=CLAIM_LEASE_SECONDS,
        )
        if other is not None:
            other_id = other.id
            await self._operations.session.rollback()
            raise ConflictException(f"Another hard delete for this user is running (operation {other_id}); "
                                    "wait for it to finish")
        if not await self._operations.claim(operation_id=operation.id, token=token, claimed_by=_CLAIMED_BY,
                                            lease_seconds=CLAIM_LEASE_SECONDS):
            raise ConflictException("This operation is already being run; wait for it to finish, then retry")
        await self._operations.session.refresh(operation)

    async def retry_step(self, *, operation_id: uuid.UUID, service: str, admin_id: uuid.UUID) -> DeletionOperationStep:
        operation = await self._operations.get_operation(operation_id)
        if operation is None:
            raise NotFoundException("Deletion operation not found")
        if operation.type == TYPE_ACCOUNT_DELETION_REQUEST:
            # Sendlo V1.1.2: worker-driven operations are never executed
            # inside an HTTP request. A retry RE-ARMS a DEAD/FAILED step
            # (fresh attempt budget) for the account-deletion-worker to run.
            return await self._rearm_worker_step(operation=operation, service=service, admin_id=admin_id)
        if service not in self._plan:
            raise ValidationException(f"Unknown service '{service}'")
        step = await self._operations.get_step(operation_id, service)
        if step is None:
            raise NotFoundException(f"No '{service}' step exists for this operation")
        await self._operations.session.refresh(step)
        if step.status == STEP_COMPLETED:
            return step  # Idempotent — already succeeded, nothing to retry.

        statuses = {s.service: s.status for s in (await self._fresh_steps(operation_id)).values()}
        missing = [name for name in self._plan if name not in statuses]
        if missing:
            # Created before H1 under the old 6-step plan. Running its steps now could delete the identity without
            # the cleanup the old plan never had; adding the missing steps is the separately authorised backfill.
            raise ConflictException(
                "This operation was created under an older deletion plan and lacks required steps "
                f"({', '.join(missing)}); it can only be completed by the separately authorised backfill"
            )
        if not admin_dependencies_met(service, statuses):
            raise ConflictException(
                f"The '{service}' step cannot run yet; waiting for: {', '.join(self._unmet(service, statuses))}"
            )
        await self._require_enforcement(user_id=operation.target_id, admin_id=admin_id,
                                        action_id=operation.action_id, operation_id=str(operation.id))

        token = uuid.uuid4()
        await self._claim_for_retry(operation=operation, token=token)
        user_id = uuid.UUID(operation.target_id)
        try:
            # Re-read under the claim: the step may have been completed by the runner that held it before us.
            step = (await self._fresh_steps(operation_id))[service]
            if step.status != STEP_COMPLETED:
                await self._run_step(operation=operation, step=step, user_id=user_id, admin_id=admin_id, token=token)
            if step.status == STEP_COMPLETED:
                # Resume: run whatever this step was blocking (the identity step included, once everything is done).
                await self._advance(operation=operation, user_id=user_id, admin_id=admin_id, token=token)
            await self._finalize(operation, token=token)
        except _ClaimLost:
            logger.warning("user_deletion_service.claim_lost", extra={"operation_id": str(operation.id)})
        finally:
            await self._operations.release_claim(operation_id=operation.id, token=token)
        return (await self._fresh_steps(operation_id))[service]
