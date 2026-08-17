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

    # ------------------------------------------------------------------
    # Plan lifecycle (Admin Control Plane project): duplicate, archive,
    # restore, delete. Reference-protection for delete lives ENTIRELY in
    # payment-service (`AdminPlanService.delete_plan`'s subscription-
    # reference count check) — this layer never re-implements or
    # second-guesses that check; a `409` from payment-service (now
    # correctly mapped by `ServiceClient`, see its own changelog note)
    # passes straight through.
    # ------------------------------------------------------------------
    async def duplicate_plan(self, *, admin_id: uuid.UUID, plan_id: str, new_slug: str, new_name: str) -> dict:
        action_id = str(uuid.uuid4())
        requested = {"new_slug": new_slug, "new_name": new_name}
        try:
            result = await self._client.duplicate_plan(
                admin_user_id=str(admin_id), action_id=action_id, plan_id=plan_id, new_slug=new_slug, new_name=new_name
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="plan.created",
                target_type="plan",
                target_id=plan_id,
                payload={
                    "action_id": action_id, "service": "payment-service", "requested": requested,
                    "detail": "duplicate", "success": False, "error": exc.message,
                },
            )
            raise

        plan_data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="plan.created",
            target_type="plan",
            target_id=plan_data.get("id"),
            payload={
                "action_id": action_id, "service": "payment-service", "requested": requested,
                "duplicated_from": plan_id, "detail": "duplicate", "after": plan_data, "success": True,
            },
        )
        return result

    async def _lifecycle_action(self, *, admin_id: uuid.UUID, plan_id: str, action: str, detail: str, call) -> dict:
        """Shared shape for archive/restore/delete — same audit
        success/failure pattern as every other mutation here, factored out
        since these three have no request body to record."""
        action_id = str(uuid.uuid4())
        try:
            result = await call(action_id)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action=action,
                target_type="plan",
                target_id=plan_id,
                payload={
                    "action_id": action_id, "service": "payment-service", "detail": detail,
                    "success": False, "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action=action,
            target_type="plan",
            target_id=plan_id,
            payload={
                "action_id": action_id, "service": "payment-service", "detail": detail,
                "after": result.get("data"), "success": True,
            },
        )
        return result

    # ------------------------------------------------------------------
    # Free Plan (Super Admin Control Plane project, §6g/D2) — reuses this
    # same service, not a parallel one; the only differences are the route
    # takes no `plan_id` (resolved server-side by payment-service) and the
    # permission the route requires is `plans.free.write`, not
    # `plans.write` (enforced at the route layer, see `app/api/v1/plans.py`).
    # ------------------------------------------------------------------
    async def get_free_plan(self, *, admin_id: uuid.UUID) -> dict:
        # Read-only — no audit entry, matching every other read-only
        # admin-scoped route in this service.
        return await self._client.get_free_plan(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def update_free_plan(self, *, admin_id: uuid.UUID, changes: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.update_free_plan(admin_user_id=str(admin_id), action_id=action_id, changes=changes)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="plan.free_updated",
                target_type="plan",
                target_id=None,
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
            action="plan.free_updated",
            target_type="plan",
            target_id=plan_data.get("id"),
            payload={
                "action_id": action_id,
                "service": "payment-service",
                "requested_changes": changes,
                "after": plan_data,
                "success": True,
            },
        )
        return result

    async def archive_plan(self, *, admin_id: uuid.UUID, plan_id: str) -> dict:
        return await self._lifecycle_action(
            admin_id=admin_id, plan_id=plan_id, action="plan.updated", detail="archived",
            call=lambda action_id: self._client.archive_plan(
                admin_user_id=str(admin_id), action_id=action_id, plan_id=plan_id
            ),
        )

    async def restore_plan(self, *, admin_id: uuid.UUID, plan_id: str) -> dict:
        return await self._lifecycle_action(
            admin_id=admin_id, plan_id=plan_id, action="plan.updated", detail="restored",
            call=lambda action_id: self._client.restore_plan(
                admin_user_id=str(admin_id), action_id=action_id, plan_id=plan_id
            ),
        )

    async def delete_plan(self, *, admin_id: uuid.UUID, plan_id: str) -> dict:
        return await self._lifecycle_action(
            admin_id=admin_id, plan_id=plan_id, action="plan.deleted", detail="deleted",
            call=lambda action_id: self._client.delete_plan(
                admin_user_id=str(admin_id), action_id=action_id, plan_id=plan_id
            ),
        )
