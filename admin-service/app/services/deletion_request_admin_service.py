"""Super Admin review of user account deletion requests (Sendlo V1.1.1).

auth-service owns the request and its lifecycle (single conditional UPDATE
per transition, DB-clock deadlines); this service proxies and records
admin-service's OWN audit entry in `admin.admin_audit_log` for every
decision, on success AND on failure — the same pattern as
`UserAdminService._audited_mutation`. Reads stay unaudited, like every
other read-only admin route.

Approval is a decision only: it never starts deletion and never cancels
billing (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.8).
"""

import uuid

from app.clients.auth_service_client import AuthServiceClient
from app.core.config import Settings
from app.repositories.account_deletion_operation_repository import AccountDeletionOperationRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.schemas.deletion_operation import DeletionOperationResponse, DeletionOperationStepResponse
from app.services.account_deletion_worker_service import WORKER_NAME, build_alerts
from sendlo_shared.exceptions import AppException


#: Alerts that are expected/informational rather than an operational fault.
_INFORMATIONAL_ALERTS = {"STEPS_RETRYING", "OPERATION_BLOCKED_ON_DEPENDENCY"}


class DeletionRequestAdminService:
    def __init__(
        self,
        *,
        client: AuthServiceClient,
        audit_log_repo: AuditLogRepository,
        operation_repo: AccountDeletionOperationRepository | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo
        self._operations = operation_repo
        self._settings = settings

    async def list_requests(
        self, *, admin_id: uuid.UUID, page: int, page_size: int, status: str | None, user_id: str | None = None
    ) -> dict:
        return await self._client.list_deletion_requests(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), page=page, page_size=page_size, status=status,
            user_id=user_id,
        )

    async def get_request(self, *, admin_id: uuid.UUID, request_id: str) -> dict:
        result = await self._client.get_deletion_request(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), request_id=request_id
        )
        if self._operations is not None and isinstance(result.get("data"), dict):
            # Sendlo V1.1.2: attach the worker's deletion operation (step
            # status, attempts, next retry, blocked dependencies), if any.
            operation = await self._operations.get_by_request_id(request_id)
            result["data"]["operation"] = await self._operation_view(operation) if operation else None
        return result

    async def _operation_view(self, operation) -> dict:
        steps = await self._operations.list_steps(operation.id)
        return DeletionOperationResponse(
            id=operation.id,
            type=operation.type,
            target_id=operation.target_id,
            status=operation.status,
            reason=operation.reason,
            started_at=operation.started_at,
            completed_at=operation.completed_at,
            steps=[DeletionOperationStepResponse.model_validate(s) for s in steps],
            deletion_request_id=operation.deletion_request_id,
            request_completed_at=operation.request_completed_at,
        ).model_dump(mode="json")

    async def health(self, *, admin_id: uuid.UUID) -> dict:
        """Operational health of the account-deletion pipeline (Sendlo
        V1.1.2). Counts and timestamps only — no user ids, no PII."""
        s = self._settings
        stats = await self._operations.stats(
            lease_seconds=s.account_deletion_worker_lease_seconds,
            stuck_after_seconds=s.account_deletion_stuck_after_seconds,
            overdue_grace_seconds=s.account_deletion_overdue_grace_seconds,
        )
        heartbeats = await self._operations.list_heartbeats(
            worker_name=WORKER_NAME, stale_seconds=s.account_deletion_heartbeat_stale_seconds
        )
        try:
            request_stats = await self._client.deletion_request_stats(
                admin_user_id=str(admin_id), action_id=str(uuid.uuid4()),
                start_grace_seconds=s.account_deletion_overdue_grace_seconds,
            )
        except AppException:
            request_stats = None
        alerts = build_alerts(stats=stats, request_stats=request_stats, pass_errors=[])
        worker_up = any(not hb["stale"] and hb["stopped_at"] is None for hb in heartbeats)
        if not worker_up:
            alerts.append({"code": "WORKER_NOT_RUNNING", "count": 1})
        faults = [a for a in alerts if a["code"] not in _INFORMATIONAL_ALERTS]
        status = "down" if not worker_up else ("degraded" if faults else "ok")
        return {
            "status": status,
            "worker": {
                "running": worker_up,
                "instances": [
                    {**hb, **{k: hb[k].isoformat() if hb[k] else None
                              for k in ("last_beat_at", "last_pass_completed_at", "stopped_at")}}
                    for hb in heartbeats
                ],
            },
            "requests": request_stats,
            **stats,
            "alerts": alerts,
        }

    async def _audited(self, *, admin_id: uuid.UUID, action: str, request_id: str, requested: dict, call) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await call(action_id)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action=action,
                target_type="account_deletion_request",
                target_id=request_id,
                payload={
                    "action_id": action_id,
                    "service": "auth-service",
                    "requested": requested,
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action=action,
            target_type="account_deletion_request",
            target_id=request_id,
            # PII-free "after" state: status and decision metadata only —
            # never the user's free-text reason or contact data.
            payload={
                "action_id": action_id,
                "service": "auth-service",
                "requested": requested,
                "after": {
                    "status": data.get("status"),
                    "user_id": data.get("user_id"),
                    "cancel_until": data.get("cancel_until"),
                    "deadline_at": data.get("deadline_at"),
                },
                "success": True,
            },
        )
        return result

    async def approve(self, *, admin_id: uuid.UUID, request_id: str) -> dict:
        return await self._audited(
            admin_id=admin_id,
            action="deletion_request.approved",
            request_id=request_id,
            requested={},
            call=lambda action_id: self._client.approve_deletion_request(
                admin_user_id=str(admin_id), action_id=action_id, request_id=request_id
            ),
        )

    async def reject(self, *, admin_id: uuid.UUID, request_id: str, reason_code: str, note: str | None) -> dict:
        return await self._audited(
            admin_id=admin_id,
            action="deletion_request.rejected",
            request_id=request_id,
            # The note is internal and documented as PII-free, but it is
            # still free text — only the reason code goes into the audit log.
            requested={"reason_code": reason_code},
            call=lambda action_id: self._client.reject_deletion_request(
                admin_user_id=str(admin_id), action_id=action_id, request_id=request_id, reason_code=reason_code, note=note
            ),
        )
