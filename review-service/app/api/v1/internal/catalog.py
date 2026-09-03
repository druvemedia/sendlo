"""`PUT /api/v1/internal/review/catalog` — admin-service-proxied bulk
upsert of one niche + its services + published questionnaire versions.

Gated by `ADMIN_SERVICE_CREDENTIAL`, no public Nginx location. Publishing a
new question-set version here never disturbs an in-progress session — those
are pinned to the version id they selected.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_catalog_service
from app.schemas.catalog import CatalogUpsertRequest
from app.services.catalog_service import CatalogService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")


@router.put("/review/catalog")
async def upsert_catalog(
    payload: CatalogUpsertRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: CatalogService = Depends(get_catalog_service),
) -> dict:
    result = await service.upsert_catalog(
        niche=payload.niche.model_dump(),
        services=[s.model_dump() for s in payload.services],
    )
    return success_response(data=result, message="Catalog upserted")
