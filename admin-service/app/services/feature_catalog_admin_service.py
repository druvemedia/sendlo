"""Wraps `PaymentServiceClient`'s feature-catalog calls with admin-service's
OWN audit record — same pattern as `PlanAdminService`/`UserAdminService`.
The DB-backed catalog in payment-service (`payment.features`) is
authoritative; this layer never hardcodes a feature list or duplicates
payment-service's key-validation logic — an unknown/invalid key is rejected
by payment-service and surfaces here as whatever error it returns (422 for
validation, 409 for a duplicate key), never re-validated a second time here.
"""

import uuid

from app.clients.payment_service_client import PaymentServiceClient
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import AppException


class FeatureCatalogAdminService:
    def __init__(self, *, client: PaymentServiceClient, audit_log_repo: AuditLogRepository) -> None:
        self._client = client
        self._audit_log_repo = audit_log_repo

    async def list_features(self, *, admin_id: uuid.UUID) -> dict:
        # Read-only — no audit entry.
        return await self._client.list_features(admin_user_id=str(admin_id), action_id=str(uuid.uuid4()))

    async def create_feature(self, *, admin_id: uuid.UUID, feature: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.create_feature(admin_user_id=str(admin_id), action_id=action_id, feature=feature)
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="feature.created",
                target_type="feature",
                target_id=None,
                payload={
                    "action_id": action_id, "service": "payment-service", "requested": feature,
                    "success": False, "error": exc.message,
                },
            )
            raise

        feature_data = result.get("data") or {}
        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="feature.created",
            target_type="feature",
            target_id=feature_data.get("id"),
            payload={
                "action_id": action_id, "service": "payment-service", "requested": feature,
                "after": feature_data, "success": True,
            },
        )
        return result

    async def update_feature(self, *, admin_id: uuid.UUID, feature_id: str, changes: dict) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.update_feature(
                admin_user_id=str(admin_id), action_id=action_id, feature_id=feature_id, changes=changes
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="feature.updated",
                target_type="feature",
                target_id=feature_id,
                payload={
                    "action_id": action_id, "service": "payment-service", "requested_changes": changes,
                    "success": False, "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="feature.updated",
            target_type="feature",
            target_id=feature_id,
            payload={
                "action_id": action_id, "service": "payment-service", "requested_changes": changes,
                "after": result.get("data"), "success": True,
            },
        )
        return result

    async def set_feature_status(self, *, admin_id: uuid.UUID, feature_id: str, status: str) -> dict:
        action_id = str(uuid.uuid4())
        try:
            result = await self._client.set_feature_status(
                admin_user_id=str(admin_id), action_id=action_id, feature_id=feature_id, status=status
            )
        except AppException as exc:
            await self._audit_log_repo.record(
                admin_user_id=admin_id,
                action="feature.status_changed",
                target_type="feature",
                target_id=feature_id,
                payload={
                    "action_id": action_id, "service": "payment-service", "requested": {"status": status},
                    "success": False, "error": exc.message,
                },
            )
            raise

        await self._audit_log_repo.record(
            admin_user_id=admin_id,
            action="feature.status_changed",
            target_type="feature",
            target_id=feature_id,
            payload={
                "action_id": action_id, "service": "payment-service", "requested": {"status": status},
                "after": result.get("data"), "success": True,
            },
        )
        return result
