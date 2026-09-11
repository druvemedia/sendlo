"""`/api/v1/review/catalog` — GAP-5 owner-facing niche/service catalog
discovery (creator JWT, read-only).

Auth decision (documented per the review-service security model, not
guessed): every other `/api/v1/review/*` console route requires a creator
JWT (`get_current_user_id`) even where the underlying data carries no
per-business scoping of its own (the catalog is a shared, global
reference table — see `app/models/niche.py`). This route follows the same
rule rather than becoming the one unauthenticated exception on the
console surface: it is reachable only from an authenticated owner's
console, is never called by the anonymous public collector (which already
has its own `GET /r/{token}/services`, scoped to one campaign's adopted
services, for that purpose), and consistency with every sibling route
matters more here than the catalog content itself being sensitive.

Read-only: no route here can create, edit or delete a niche/service — that
remains admin-service-proxied only (GAP-1's `/internal/review/catalog`).
"""

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_catalog_service, get_current_user_id
from app.schemas.catalog_console import CatalogNicheItem, CatalogResponse, CatalogServiceItem
from app.services.catalog_service import CatalogService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


@router.get("/catalog")
async def list_catalog(
    include_inactive: bool = Query(False),
    _user_id=Depends(get_current_user_id),
    service: CatalogService = Depends(get_catalog_service),
) -> dict:
    rows = await service.list_catalog_for_console(include_inactive=include_inactive)
    payload = CatalogResponse(
        niches=[
            CatalogNicheItem(
                id=row["niche"].id,
                slug=row["niche"].slug,
                name=row["niche"].name,
                is_active=row["niche"].is_active,
                services=[
                    CatalogServiceItem(
                        id=s.id,
                        slug=s.slug,
                        name=s.name,
                        description=s.description,
                        position=s.position,
                        is_active=s.is_active,
                    )
                    for s in row["services"]
                ],
            )
            for row in rows
        ]
    )
    return success_response(data=payload.model_dump(mode="json"))
