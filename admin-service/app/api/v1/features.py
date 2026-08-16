"""`/api/v1/admin/features/*` — proxies to payment-service's
`/api/v1/internal/features` (see
`payment-service/app/api/v1/internal_feature.py`). The DB-backed catalog
there is authoritative — this router never hardcodes a feature list, and
there is deliberately no `DELETE`: a feature key that has ever appeared in
a `Plan.features`/entitlement-override JSON cannot be safely removed
without risking orphaning that JSON. `PATCH .../status` (deprecate/
reactivate) is the safe substitute.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_feature_catalog_admin_service, require_permission
from app.schemas.feature import FeatureCreateRequest, FeatureStatusRequest, FeatureUpdateRequest
from app.services.feature_catalog_admin_service import FeatureCatalogAdminService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/features")


@router.get("")
async def list_features(
    admin_id=Depends(require_permission("features.read")),
    service: FeatureCatalogAdminService = Depends(get_feature_catalog_admin_service),
) -> dict:
    result = await service.list_features(admin_id=admin_id)
    return success_response(data=result.get("data"))


@router.post("")
async def create_feature(
    payload: FeatureCreateRequest,
    admin_id=Depends(require_permission("features.write")),
    service: FeatureCatalogAdminService = Depends(get_feature_catalog_admin_service),
) -> dict:
    result = await service.create_feature(admin_id=admin_id, feature=payload.model_dump())
    return success_response(data=result.get("data"), message="Feature created")


@router.patch("/{feature_id}")
async def update_feature(
    feature_id: str,
    payload: FeatureUpdateRequest,
    admin_id=Depends(require_permission("features.write")),
    service: FeatureCatalogAdminService = Depends(get_feature_catalog_admin_service),
) -> dict:
    result = await service.update_feature(admin_id=admin_id, feature_id=feature_id, changes=payload.to_changes())
    return success_response(data=result.get("data"), message="Feature updated")


@router.patch("/{feature_id}/status")
async def set_feature_status(
    feature_id: str,
    payload: FeatureStatusRequest,
    admin_id=Depends(require_permission("features.write")),
    service: FeatureCatalogAdminService = Depends(get_feature_catalog_admin_service),
) -> dict:
    result = await service.set_feature_status(admin_id=admin_id, feature_id=feature_id, status=payload.status)
    return success_response(data=result.get("data"), message="Feature status updated")
