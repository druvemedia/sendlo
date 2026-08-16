"""Wraps `AuthServiceClient`'s user-lifecycle calls with admin-service's OWN
audit record (`admin.admin_audit_log`) — the exact same pattern
`PlanAdminService` established for plan mutations: recorded on both success
AND failure, correlated with auth-service's own domain state via a shared
`action_id`, never merged. auth-service remains the sole owner of user
identity/lifecycle state — this service only proxies + audits.
"""

import uuid

from app.clients.auth_service_client import AuthServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class UserAdminService:
    def __init__(self, *, client: AuthServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def _audited_mutation(
        self, *, admin_id: uuid.UUID, action: str, target_id: str, requested: dict, call
    ) -> dict:
        """Shared success/failure audit wrapper — every user-lifecycle
        mutation below has the identical shape (call auth-service, record
        the outcome, re-raise on failure), so this is factored out rather
        than repeated four times."""
        action_id = str(uuid.uuid4())
        try:
            result = await call(action_id)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action=action,
                target_type="user",
                target_id=target_id,
                payload={
                    "action_id": action_id,
                    "service": "auth-service",
                    "requested": requested,
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action=action,
            target_type="user",
            target_id=target_id,
            payload={
                "action_id": action_id,
                "service": "auth-service",
                "requested": requested,
                "after": result.get("data"),
                "success": True,
            },
        )
        return result

    async def get_user(self, *, admin_id: uuid.UUID, user_id: str) -> dict:
        # Read-only — no audit entry, matching every other read-only
        # admin-scoped route in this service.
        return await self._client.get_user(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), user_id=user_id)

    async def update_user(
        self, *, admin_id: uuid.UUID, user_id: str, name: str | None, phone: str | None
    ) -> dict:
        return await self._audited_mutation(
            admin_id=admin_id,
            action="user.updated",
            target_id=user_id,
            requested={"name": name, "phone": phone},
            call=lambda action_id: self._client.update_user(
                admin_user_id=str(admin_id), action_id=action_id, user_id=user_id, name=name, phone=phone
            ),
        )

    async def set_user_status(
        self, *, admin_id: uuid.UUID, user_id: str, is_active: bool, reason: str | None
    ) -> dict:
        action = "user.activated" if is_active else "user.suspended"
        return await self._audited_mutation(
            admin_id=admin_id,
            action=action,
            target_id=user_id,
            requested={"is_active": is_active, "reason": reason},
            call=lambda action_id: self._client.set_user_status(
                admin_user_id=str(admin_id), action_id=action_id, user_id=user_id, is_active=is_active, reason=reason
            ),
        )

    async def delete_user(self, *, admin_id: uuid.UUID, user_id: str, reason: str) -> dict:
        return await self._audited_mutation(
            admin_id=admin_id,
            action="user.deleted",
            target_id=user_id,
            requested={"reason": reason},
            call=lambda action_id: self._client.delete_user(
                admin_user_id=str(admin_id), action_id=action_id, user_id=user_id, reason=reason
            ),
        )

    async def restore_user(self, *, admin_id: uuid.UUID, user_id: str) -> dict:
        return await self._audited_mutation(
            admin_id=admin_id,
            action="user.restored",
            target_id=user_id,
            requested={},
            call=lambda action_id: self._client.restore_user(
                admin_user_id=str(admin_id), action_id=action_id, user_id=user_id
            ),
        )
