"""`/api/v1/internal/review/catalog` — admin-service-proxied catalog
management: bulk upsert of one niche + its services + published
questionnaire versions, plus (RC-8) read-only discovery so the Super Admin
catalog screen is no longer a form that always starts blank.

Gated by `ADMIN_SERVICE_CREDENTIAL`, no public Nginx location. Publishing a
new question-set version here never disturbs an in-progress session — those
are pinned to the version id they selected.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_catalog_service
from app.schemas.catalog import (
    CatalogUpsertRequest,
    NicheAdminCombinedQuestionnaire,
    NicheAdminDetailResponse,
    NicheAdminListResponse,
    NicheAdminServiceItem,
    NicheAdminSummary,
)
from app.schemas.questionnaire_draft import DraftOption, DraftQuestion
from app.services.catalog_service import CatalogService
from sendlo_shared.exceptions import NotFoundException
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


@router.get("/review/catalog/niches")
async def list_niches(
    include_inactive: bool = True,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: CatalogService = Depends(get_catalog_service),
) -> dict:
    rows = await service.list_niches_for_admin(include_inactive=include_inactive)
    payload = NicheAdminListResponse(
        niches=[
            NicheAdminSummary(
                id=row["niche"].id,
                slug=row["niche"].slug,
                name=row["niche"].name,
                is_active=row["niche"].is_active,
                service_count=row["service_count"],
                has_combined_questionnaire=row["has_combined_questionnaire"],
            )
            for row in rows
        ]
    )
    return success_response(data=payload.model_dump(mode="json"))


@router.get("/review/catalog/niches/{niche_id}")
async def get_niche(
    niche_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: CatalogService = Depends(get_catalog_service),
) -> dict:
    detail = await service.get_niche_detail(niche_id)
    if detail is None:
        raise NotFoundException("Niche not found")
    combined = None
    if detail["combined_version"] is not None:
        v = detail["combined_version"]
        combined = NicheAdminCombinedQuestionnaire(
            question_set_id=detail["combined_question_set_id"],
            version_id=v.id,
            version=v.version,
            status=v.status.value,
            published_at=v.published_at,
            questions=[
                DraftQuestion(
                    id=str(q.id),
                    kind=q.kind.value,
                    prompt=q.prompt,
                    position=q.position,
                    is_required=q.is_required,
                    max_length=q.max_length,
                    options=[
                        DraftOption(id=str(o.id), value=o.value, label=o.label, position=o.position)
                        for o in q.options
                    ],
                )
                for q in detail["combined_questions"]
            ],
        )
    payload = NicheAdminDetailResponse(
        id=detail["niche"].id,
        slug=detail["niche"].slug,
        name=detail["niche"].name,
        is_active=detail["niche"].is_active,
        services=[
            NicheAdminServiceItem(
                id=s.id, slug=s.slug, name=s.name, description=s.description,
                position=s.position, is_active=s.is_active,
            )
            for s in detail["services"]
        ],
        combined_questionnaire=combined,
    )
    return success_response(data=payload.model_dump(mode="json"))
