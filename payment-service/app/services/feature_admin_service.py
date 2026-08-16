"""Admin-authored feature-catalog mutations — Admin Control Plane project.
Replaces `sendlo_shared.feature_registry.FEATURE_PATHS` (a hardcoded
frozenset requiring a shared-lib code change + redeploy of every consuming
service to add a feature key) with a DB-backed catalog admins manage
through this service. `AdminPlanService`/`EntitlementOverrideService`
validate `Plan.features`/`*_override` leaf paths against this catalog
(`FeatureRepository.list_active_keys()`), not this module directly.

No `delete_feature` exists — a key that has ever appeared in any
`Plan.features`/`*_override` JSON cannot be safely removed without risking
silently orphaning that JSON. `set_status(DEPRECATED)` is the safe
substitute: rejected on new writes, still resolves fine on read.
"""

import uuid

from app.models.enums import FeatureStatus, FeatureType
from app.models.feature import Feature
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.feature_repository import FeatureRepository
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException

_MUTABLE_FIELDS = {"name", "description", "default_value", "is_configurable"}


class FeatureAdminService:
    def __init__(self, *, feature_repo: FeatureRepository, audit_log_repo: AuditLogRepository) -> None:
        self._features = feature_repo
        self._audit_log_repo = audit_log_repo

    async def list_features(self) -> list[Feature]:
        return await self._features.list_all()

    async def create_feature(self, *, admin_user_id: str, action_id: str | None = None, data: dict) -> Feature:
        if await self._features.get_by_key(data["key"]) is not None:
            raise ConflictException(f"A feature with key '{data['key']}' already exists")

        try:
            feature_type = FeatureType(data["type"])
        except ValueError as exc:
            raise ValidationException(f"Invalid type '{data['type']}'") from exc

        feature = Feature(
            key=data["key"],
            name=data["name"],
            description=data.get("description"),
            type=feature_type,
            default_value=data.get("default_value", False),
            is_configurable=data.get("is_configurable", False),
            status=FeatureStatus.ACTIVE,
        )
        await self._features.create(feature)
        await self._audit_log_repo.record(
            entity_type="feature",
            entity_id=feature.id,
            action="feature.created",
            payload={"admin_user_id": admin_user_id, "action_id": action_id, **{k: v for k, v in data.items()}},
        )
        return feature

    async def update_feature(
        self, *, admin_user_id: str, action_id: str | None = None, feature_id: uuid.UUID, changes: dict
    ) -> Feature:
        feature = await self._features.get_by_id(feature_id)
        if feature is None:
            raise NotFoundException("Feature not found")

        unknown = set(changes) - _MUTABLE_FIELDS
        if unknown:
            raise ValidationException(f"Fields not editable via this endpoint: {sorted(unknown)}")

        before = {field: getattr(feature, field) for field in changes}
        for field, value in changes.items():
            setattr(feature, field, value)
        await self._features.save(feature)

        await self._audit_log_repo.record(
            entity_type="feature",
            entity_id=feature.id,
            action="feature.updated",
            payload={"admin_user_id": admin_user_id, "action_id": action_id, "before": before, "after": changes},
        )
        return feature

    async def set_status(
        self, *, admin_user_id: str, action_id: str | None = None, feature_id: uuid.UUID, status: str
    ) -> Feature:
        feature = await self._features.get_by_id(feature_id)
        if feature is None:
            raise NotFoundException("Feature not found")

        try:
            new_status = FeatureStatus(status)
        except ValueError as exc:
            raise ValidationException(f"Invalid status '{status}'") from exc

        previous = feature.status
        if previous != new_status:
            feature.status = new_status
            await self._features.save(feature)
            await self._audit_log_repo.record(
                entity_type="feature",
                entity_id=feature.id,
                action="feature.updated",
                payload={
                    "admin_user_id": admin_user_id,
                    "action_id": action_id,
                    "before": {"status": previous.value},
                    "after": {"status": new_status.value},
                },
            )
        return feature
