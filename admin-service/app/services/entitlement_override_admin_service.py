"""Wraps `PaymentServiceClient`'s entitlement-override/admin-assign calls
with admin-service's OWN audit record (`admin.admin_audit_log`) - the exact
same pattern `PlanAdminService` already established for plan mutations
(Admin Panel Phase 1.1 hardening, Phase 1): recorded on both success AND
failure, correlated with payment-service's own `payment.audit_log` entry
via a shared `action_id`, never merged.
"""

import uuid

from app.clients.payment_service_client import PaymentServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class EntitlementOverrideAdminService:
    def __init__(self, *, client: PaymentServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def get_override(self, *, admin_id: uuid.UUID, subscription_id: str) -> dict:
        # Read-only - no audit entry, matching every other read-only
        # admin-scoped route in this service.
        return await self._client.get_entitlement_override(
            admin_user_id=str(admin_id), action_id=str(uuid.uuid4()), subscription_id=subscription_id
        )

    async def set_override(self, *, admin_id: uuid.UUID, subscription_id: str, override: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.set_entitlement_override(
                admin_user_id=str(admin_id), action_id=action_id, subscription_id=subscription_id, override=override
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="subscription.entitlement_override.set",
                target_type="subscription",
                target_id=subscription_id,
                payload={
                    "action_id": action_id,
                    "service": "payment-service",
                    "requested": override,
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="subscription.entitlement_override.set",
            target_type="subscription",
            target_id=subscription_id,
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "after": result.get("data"),
                "success": True,
            },
        )
        return result

    async def delete_override(self, *, admin_id: uuid.UUID, subscription_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.delete_entitlement_override(
                admin_user_id=str(admin_id), action_id=action_id, subscription_id=subscription_id
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="subscription.entitlement_override.delete",
                target_type="subscription",
                target_id=subscription_id,
                payload={"action_id": action_id, "service": "payment-service", "success": False, "error": exc.message},
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="subscription.entitlement_override.delete",
            target_type="subscription",
            target_id=subscription_id,
            payload={"action_id": action_id, "service": "payment-service", "after": result.get("data"), "success": True},
        )
        return result

    async def admin_assign_plan(self, *, admin_id: uuid.UUID, user_id: str, plan_id: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.admin_assign_plan(
                admin_user_id=str(admin_id), action_id=action_id, user_id=user_id, plan_id=plan_id
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="subscription.admin_assign",
                target_type="subscription",
                target_id=None,
                payload={
                    "action_id": action_id,
                    "service": "payment-service",
                    "requested": {"user_id": user_id, "plan_id": plan_id},
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        subscription_data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="subscription.admin_assign",
            target_type="subscription",
            target_id=subscription_data.get("id"),
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "requested": {"user_id": user_id, "plan_id": plan_id},
                "after": subscription_data,
                "success": True,
            },
        )
        return result

    async def admin_cancel_subscription(
        self, *, admin_id: uuid.UUID, subscription_id: str, refund: bool, reason: str | None
    ) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.admin_cancel_subscription(
                admin_user_id=str(admin_id), action_id=action_id, subscription_id=subscription_id,
                refund=refund, reason=reason,
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="subscription.admin_cancelled",
                target_type="subscription",
                target_id=subscription_id,
                payload={
                    "action_id": action_id,
                    "service": "payment-service",
                    "requested": {"refund": refund, "reason": reason},
                    "success": False,
                    "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="subscription.admin_cancelled",
            target_type="subscription",
            target_id=subscription_id,
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "requested": {"refund": refund, "reason": reason},
                "after": result.get("data"),
                "success": True,
            },
        )
        return result
