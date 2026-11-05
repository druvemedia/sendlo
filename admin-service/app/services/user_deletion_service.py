"""Orchestrates the cross-service user hard-delete saga (Super Admin
Control Plane project, Part C1/H5 of
`docs/SUPER_ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md`).

This is deliberately NOT a distributed transaction — no such thing exists
across independently-owned services with no shared database. It is a saga:
each owning service's `/internal/users/{id}/purge` route is called in
turn, its outcome recorded as a `DeletionOperationStep`, and a failure in
one step does not abort the remaining steps (a step failing to reach
automation-service should not prevent purging instagram-service data too).
The operation's final `status` is `COMPLETED` only if every step succeeded;
otherwise `PARTIALLY_FAILED`, and any `FAILED` step can be retried
individually via `retry_step` without re-running steps that already
succeeded (every purge endpoint is itself idempotent — a repeat call for a
user with nothing left to delete is a safe no-op).

Service order is deliberate: automation-service, instagram-service, and
notification-service (pure content, no financial data — Gate 9 added
notification-service to this same tier: preferences/device-tokens/in-app
notifications/deliveries are all creator-owned, non-financial data, exactly
like Instagram accounts or automations) first, payment-service (which
decides per-subscription whether to retain or delete based on payment
history) next, whatsapp-service (WhatsApp Core Feature Phase 1C — same
creator-owned, non-financial tier as instagram-service; added after this
saga's original build, deferred from that project's Phase 1A per its own
explicit note) next, and auth-service (the identity record itself) LAST —
a failure in any earlier step still leaves the user's identity resolvable
and the operation retryable; the auth-service step is the actual point of
no return.

`action_id` is generated once per operation and threaded through every
downstream call (`X-Admin-Action-ID`) AND every step retry, so the full
saga — across four services' own logs — is one grep away from full
correlation (Part H6 of the plan).
"""

import uuid
from typing import Awaitable, Callable

from app.clients.auth_service_client import AuthServiceClient
from app.clients.automation_service_client import AutomationServiceClient
from app.clients.instagram_service_client import InstagramServiceClient
from app.clients.notification_service_client import NotificationServiceClient
from app.clients.payment_service_client import PaymentServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.models.deletion_operation import (
    OPERATION_COMPLETED,
    OPERATION_IN_PROGRESS,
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
from sendlo_shared.exceptions import AppException, ConflictException, NotFoundException, ValidationException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("admin-service.user_deletion_service")

_OPERATION_TYPE = "USER_HARD_DELETE"
# Order matters — see module docstring. whatsapp-service inserted
# immediately before auth-service; every pre-existing entry keeps its
# exact relative order.
_SERVICE_ORDER = [
    "automation-service",
    "instagram-service",
    "notification-service",
    "payment-service",
    "whatsapp-service",
    "auth-service",
]


class UserDeletionService:
    def __init__(
        self,
        *,
        operation_repo: DeletionOperationRepository,
        audit_log_repo: AuditLogRepository,
        auth_client: AuthServiceClient,
        payment_client: PaymentServiceClient,
        automation_client: AutomationServiceClient,
        instagram_client: InstagramServiceClient,
        notification_client: NotificationServiceClient,
        whatsapp_client: WhatsAppServiceClient,
    ) -> None:
        self._operations = operation_repo
        self._audit_log = audit_log_repo
        self._auth_client = auth_client
        self._clients: dict[str, Callable[..., Awaitable[dict]]] = {
            "auth-service": auth_client.purge_user,
            "payment-service": payment_client.purge_user,
            "automation-service": automation_client.purge_user,
            "instagram-service": instagram_client.purge_user,
            "notification-service": notification_client.purge_user,
            "whatsapp-service": whatsapp_client.purge_user,
        }

    async def ensure_no_open_deletion_request(self, *, user_id: uuid.UUID, admin_id: uuid.UUID) -> None:
        """Sendlo V1.1 (final audit §4.8 R7): guard for the MANUAL
        `POST /admin/users/{id}/hard-delete` entry point. A user with an open
        account deletion request (PENDING / APPROVED / DELETING) is owned by
        that request's lifecycle — a manual hard delete must neither cut the
        user's 7-day cancellation window short nor race the deletion worker.

        Must run BEFORE `start()`: auth-service's own purge step also
        refuses PENDING/APPROVED, but it runs LAST in the saga, after every
        other service's data would already be gone. Fails closed — if
        auth-service can't answer, the exception propagates and nothing is
        deleted. Kept separate from `start()` so the V1.1.2 deletion worker
        can run the saga for its own DELETING request."""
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

    async def start(self, *, user_id: uuid.UUID, admin_id: uuid.UUID, reason: str) -> DeletionOperation:
        if not reason or not reason.strip():
            raise ValidationException(
                "A reason is required to hard-delete a user", errors=[{"field": "reason", "message": "required"}]
            )

        action_id = str(uuid.uuid4())
        operation = await self._operations.create_operation(
            type=_OPERATION_TYPE,
            target_id=str(user_id),
            initiated_by_admin_id=admin_id,
            reason=reason,
            action_id=action_id,
            started_at=utcnow(),
        )
        await self._audit_log.record(
            admin_user_id=admin_id,
            action="user.hard_delete_started",
            target_type="user",
            target_id=str(user_id),
            payload={"operation_id": str(operation.id), "action_id": action_id, "reason": reason},
        )

        for service in _SERVICE_ORDER:
            step = await self._operations.create_step(operation_id=operation.id, service=service)
            await self._run_step(operation=operation, step=step, user_id=user_id, admin_id=admin_id)

        await self._finalize(operation)
        return operation

    async def _run_step(
        self, *, operation: DeletionOperation, step: DeletionOperationStep, user_id: uuid.UUID, admin_id: uuid.UUID
    ) -> None:
        step.status = STEP_IN_PROGRESS
        step.attempted_at = utcnow()
        await self._operations.save(step)

        try:
            call = self._clients[step.service]
            result = await call(admin_user_id=str(admin_id), action_id=operation.action_id, user_id=str(user_id))
            step.status = STEP_COMPLETED
            step.completed_at = utcnow()
            step.result = result.get("data")
            # Gate 9 live-verification finding: a retry that now succeeds
            # must clear the PREVIOUS attempt's `error` — otherwise a
            # COMPLETED step still shows a stale failure message, which
            # falsely represents partial-failure/retry state to whoever
            # reads the operation afterward.
            step.error = None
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
        except AppException as exc:
            step.status = STEP_FAILED
            step.error = exc.message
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
                    "error_code": exc.error_code,
                    "status_code": exc.status_code,
                },
            )
            await self._audit_log.record(
                admin_user_id=admin_id,
                action="user.hard_delete_step_failed",
                target_type="user",
                target_id=str(user_id),
                payload={
                    "operation_id": str(operation.id), "action_id": operation.action_id,
                    "service": step.service, "success": False, "error": exc.message,
                },
            )

    async def _finalize(self, operation: DeletionOperation) -> None:
        steps = await self._operations.list_steps(operation.id)
        all_completed = all(s.status == STEP_COMPLETED for s in steps)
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

    async def get_operation(self, operation_id: uuid.UUID) -> tuple[DeletionOperation, list[DeletionOperationStep]]:
        operation = await self._operations.get_operation(operation_id)
        if operation is None:
            raise NotFoundException("Deletion operation not found")
        steps = await self._operations.list_steps(operation_id)
        return operation, steps

    async def retry_step(self, *, operation_id: uuid.UUID, service: str, admin_id: uuid.UUID) -> DeletionOperationStep:
        operation = await self._operations.get_operation(operation_id)
        if operation is None:
            raise NotFoundException("Deletion operation not found")
        if operation.type == TYPE_ACCOUNT_DELETION_REQUEST:
            # Sendlo V1.1.2: worker-driven operations are never executed
            # inside an HTTP request. A retry RE-ARMS a DEAD/FAILED step
            # (fresh attempt budget) for the account-deletion-worker to run.
            return await self._rearm_worker_step(operation=operation, service=service, admin_id=admin_id)
        if service not in self._clients:
            raise ValidationException(f"Unknown service '{service}'")
        step = await self._operations.get_step(operation_id, service)
        if step is None:
            raise NotFoundException(f"No '{service}' step exists for this operation")
        if step.status == STEP_COMPLETED:
            return step  # Idempotent — already succeeded, nothing to retry.

        operation.status = OPERATION_IN_PROGRESS
        await self._operations.save(operation)
        await self._run_step(
            operation=operation, step=step, user_id=uuid.UUID(operation.target_id), admin_id=admin_id
        )
        await self._finalize(operation)
        return step
