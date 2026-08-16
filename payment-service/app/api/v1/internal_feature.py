"""`/api/v1/internal/features` — admin-scoped feature-catalog authoring.

Consumed exclusively by admin-service, same trust boundary as
`internal_plan.py` (`get_admin_service_caller`, not the creator JWT
dependency; not registered in nginx's public ingress). This is the ONLY
feature-catalog-authoring surface — see `FeatureAdminService` for why there
is deliberately no `DELETE`.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_feature_admin_service
from app.schemas.internal_admin import (
    InternalFeatureCreateRequest,
    InternalFeatureResponse,
    InternalFeatureStatusRequest,
    InternalFeatureUpdateRequest,
)
from app.services.feature_admin_service import FeatureAdminService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter()


@router.get("/features")
async def list_features(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: FeatureAdminService = Depends(get_feature_admin_service),
) -> dict:
    features = await service.list_features()
    data = [InternalFeatureResponse.model_validate(feature).model_dump(mode="json") for feature in features]
    return success_response(data=data)


@router.post("/features")
async def create_feature(
    payload: InternalFeatureCreateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: FeatureAdminService = Depends(get_feature_admin_service),
) -> dict:
    feature = await service.create_feature(
        admin_user_id=caller.admin_user_id, action_id=caller.action_id, data=payload.model_dump()
    )
    return success_response(
        data=InternalFeatureResponse.model_validate(feature).model_dump(mode="json"), message="Feature created"
    )


@router.patch("/features/{feature_id}")
async def update_feature(
    feature_id: uuid.UUID,
    payload: InternalFeatureUpdateRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: FeatureAdminService = Depends(get_feature_admin_service),
) -> dict:
    feature = await service.update_feature(
        admin_user_id=caller.admin_user_id,
        action_id=caller.action_id,
        feature_id=feature_id,
        changes=payload.to_changes(),
    )
    return success_response(
        data=InternalFeatureResponse.model_validate(feature).model_dump(mode="json"), message="Feature updated"
    )


@router.patch("/features/{feature_id}/status")
async def set_feature_status(
    feature_id: uuid.UUID,
    payload: InternalFeatureStatusRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: FeatureAdminService = Depends(get_feature_admin_service),
) -> dict:
    feature = await service.set_status(
        admin_user_id=caller.admin_user_id,
        action_id=caller.action_id,
        feature_id=feature_id,
        status=payload.status,
    )
    return success_response(
        data=InternalFeatureResponse.model_validate(feature).model_dump(mode="json"), message="Feature status updated"
    )
