"""Wraps `PaymentServiceClient`'s plan-mutation calls with admin-service's
OWN audit record (`admin.admin_audit_log`).

Admin Panel Phase 1.1 hardening, Phase 1: plan mutations previously wrote
only to payment-service's own `payment.audit_log`, invisible to the Admin
Panel's own Audit Logs screen. This is NOT a copy of that log (rejected
option — see the Phase 1.1 audit's Section 7): admin-service records what
IT knows — who initiated the action, what was requested, what came back,
and whether the call succeeded — recorded on both success AND failure, so
a failed downstream call is no longer invisible. payment-service's own
audit_log remains the authoritative domain-level (before/after plan state)
record; the two are correlated by `action_id`, never merged.
"""

import uuid

from app.clients.payment_service_client import PaymentServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class PlanAdminService:
    def __init__(self, *, client: PaymentServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def list_plans(self, *, admin_id: uuid.UUID) -> dict:
        # Read-only — no audit entry, matching every other read-only
        # admin-scoped route in this service.
        return await self._client.list_plans(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def create_plan(self, *, admin_id: uuid.UUID, plan: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.create_plan(admin_user_id=str(admin_id), action_id=action_id, plan=plan)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="plan.create",
                target_type="plan",
                target_id=None,
                payload={
                    "action_id": action_id,
                    "service": "payment-service",
                    "requested": plan,
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        plan_data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="plan.create",
            target_type="plan",
            target_id=plan_data.get("id"),
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "after": plan_data,
                "success": True,
            },
        )
        return result

    async def update_plan(self, *, admin_id: uuid.UUID, plan_id: str, changes: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.update_plan(
                admin_user_id=str(admin_id), action_id=action_id, plan_id=plan_id, changes=changes
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="plan.update",
                target_type="plan",
                target_id=plan_id,
                payload={
                    "action_id": action_id,
                    "service": "payment-service",
                    "requested_changes": changes,
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        plan_data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="plan.update",
            target_type="plan",
            target_id=plan_id,
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "requested_changes": changes,
                "after": plan_data,
                "success": True,
            },
        )
        return result
