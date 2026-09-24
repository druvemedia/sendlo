"""`/api/v1/admin/review/*` — proxies to review-service's
`/api/v1/internal/review/*` (GAP-1, Review Collector Super Admin surface).
review-service had zero admin-service integration before this project.

Every route implements ONLY a capability that already exists upstream —
verified against review-service's real source, listed in each docstring
below and in `docs/REVIEW_ADMIN_GAP_CONTRACT.md`. Three capabilities the
frontend's gated UI anticipates have NO corresponding upstream route and
are deliberately NOT added here (inventing them would mean faking a
response, which this phase's instructions prohibit):

  - `GET /review/catalog` (read side) — review-service has no catalog GET
  - `GET /review/businesses/{id}/context` — review-service has no context GET
  - `GET /review/businesses` (lookup/search) — no such route exists anywhere

This is platform-wide configuration, not owner-scoped data: AI provider
chain, global catalog, and per-service questionnaire drafts have no
business/owner concept at all (`business_id` is null on every version this
router touches). The one business-scoped exception is the context PUT,
which operates on whatever `business_id` the caller supplies — same
platform-wide-admin posture as every other Super Admin Control Plane route
in this file's siblings (e.g. `/admin/users/{id}`): the id is validated for
shape (a real UUID) and existence (review-service 404s an unknown one), but
never checked against "does this admin own it" — Super Admins are not
owners and are not subject to owner-only ownership checks by design.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_review_admin_service, require_permission
from app.schemas.review_admin import (
    ReviewAIImageProvidersReplaceRequest,
    ReviewAIProvidersReplaceRequest,
    ReviewCatalogUpsertRequest,
    ReviewBusinessContextIn,
    ReviewGenerateDraftRequest,
)
from app.services.review_admin_service import ReviewAdminService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")


# ------------------------------------------------------------------ AI providers
# Verified: GET/PUT /api/v1/internal/review/ai/providers
# (review-service app/api/v1/internal/ai_providers.py).
@router.get("/ai/providers")
async def get_ai_providers(
    admin_id: uuid.UUID = Depends(require_permission("review_ai.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.get_ai_providers(admin_id=admin_id)
    return success_response(data=result.get("data"))


@router.put("/ai/providers")
async def replace_ai_providers(
    payload: ReviewAIProvidersReplaceRequest,
    admin_id: uuid.UUID = Depends(require_permission("review_ai.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.replace_ai_providers(
        admin_id=admin_id, providers=[p.model_dump() for p in payload.providers]
    )
    return success_response(data=result.get("data"), message="AI provider configuration updated")


# --------------------------------------------------------------- AI image providers
# GMB-10D.3. Verified: GET/PUT /api/v1/internal/review/ai/image-providers
# (review-service app/api/v1/internal/ai_image_providers.py). A separate chain
# from the text providers above; the same review_ai.* permissions guard it
# (the same "global AI provider configuration" domain). The GET response also
# carries the static supported-model `catalog` the admin UI renders its
# provider -> model dropdowns from.
@router.get("/ai/image-providers")
async def get_ai_image_providers(
    admin_id: uuid.UUID = Depends(require_permission("review_ai.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.get_ai_image_providers(admin_id=admin_id)
    return success_response(data=result.get("data"))


@router.put("/ai/image-providers")
async def replace_ai_image_providers(
    payload: ReviewAIImageProvidersReplaceRequest,
    admin_id: uuid.UUID = Depends(require_permission("review_ai.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.replace_ai_image_providers(
        admin_id=admin_id, providers=[p.model_dump() for p in payload.providers]
    )
    return success_response(data=result.get("data"), message="AI image provider configuration updated")


# ------------------------------------------------------------------------ Catalog
# Verified: PUT /api/v1/internal/review/catalog (review-service
# app/api/v1/internal/catalog.py). No GET exists upstream — not proxied.
@router.put("/catalog")
async def upsert_catalog(
    payload: ReviewCatalogUpsertRequest,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.upsert_catalog(
        admin_id=admin_id,
        niche=payload.niche.model_dump(),
        services=[s.model_dump() for s in payload.services],
    )
    return success_response(data=result.get("data"), message="Catalog upserted")


# RC-8: Verified: GET /api/v1/internal/review/catalog/niches[/{niche_id}]
# (review-service app/api/v1/internal/catalog.py) — a niche's services plus
# its combined-questionnaire status, closing the "always starts blank" gap
# `upsert_catalog` above has lived with since GAP-1.
@router.get("/catalog/niches")
async def list_niches(
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.list_niches(admin_id=admin_id)
    return success_response(data=result.get("data"))


@router.get("/catalog/niches/{niche_id}")
async def get_niche(
    niche_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.get_niche(admin_id=admin_id, niche_id=str(niche_id))
    return success_response(data=result.get("data"))


# ------------------------------------------------------------ Questionnaire drafts
# Verified: POST/GET .../questionnaire-drafts, GET/POST .../{version_id}[/publish|discard]
# (review-service app/api/v1/internal/questionnaire_drafts.py). Returns the
# GLOBAL (business_id=null) template draft for one catalog service — distinct
# from the owner console's per-business questionnaire. No manual question/
# option editing exists upstream; not exposed here either.
@router.post("/catalog/services/{service_id}/questionnaire-drafts")
async def generate_questionnaire_draft(
    service_id: uuid.UUID,
    payload: ReviewGenerateDraftRequest,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.generate_questionnaire_draft(
        admin_id=admin_id,
        service_id=str(service_id),
        objective=payload.objective,
        context=payload.context.model_dump(exclude_unset=True),
    )
    return success_response(data=result.get("data"), message="Global questionnaire draft generated")


@router.get("/catalog/services/{service_id}/questionnaire-drafts")
async def list_questionnaire_drafts(
    service_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.list_questionnaire_drafts(admin_id=admin_id, service_id=str(service_id))
    return success_response(data=result.get("data"))


@router.get("/catalog/services/{service_id}/questionnaire-drafts/{version_id}")
async def get_questionnaire_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.get_questionnaire_draft(
        admin_id=admin_id, service_id=str(service_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"))


@router.post("/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish")
async def publish_questionnaire_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.publish_questionnaire_draft(
        admin_id=admin_id, service_id=str(service_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"), message="Questionnaire published")


@router.post("/catalog/services/{service_id}/questionnaire-drafts/{version_id}/discard")
async def discard_questionnaire_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.discard_questionnaire_draft(
        admin_id=admin_id, service_id=str(service_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"), message="Draft discarded")


# -------------------------------------------- RC-8: niche combined drafts
# Same shape as the per-service block above, addressed by `niche_id` —
# verified against review-service's
# app/api/v1/internal/niche_questionnaire_drafts.py. Generates the ONE
# combined question a customer under this niche answers regardless of how
# many services they selected (`_MAX_COMBINED_QUESTIONS` on the public
# side); reuses `ReviewGenerateDraftRequest` unchanged since the request
# shape (objective + context) doesn't depend on scope.
@router.post("/catalog/niches/{niche_id}/questionnaire-drafts")
async def generate_niche_questionnaire_draft(
    niche_id: uuid.UUID,
    payload: ReviewGenerateDraftRequest,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.generate_niche_questionnaire_draft(
        admin_id=admin_id,
        niche_id=str(niche_id),
        objective=payload.objective,
        context=payload.context.model_dump(exclude_unset=True),
    )
    return success_response(data=result.get("data"), message="Combined questionnaire draft generated")


@router.get("/catalog/niches/{niche_id}/questionnaire-drafts")
async def list_niche_questionnaire_drafts(
    niche_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.list_niche_questionnaire_drafts(admin_id=admin_id, niche_id=str(niche_id))
    return success_response(data=result.get("data"))


@router.get("/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}")
async def get_niche_questionnaire_draft(
    niche_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.read")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.get_niche_questionnaire_draft(
        admin_id=admin_id, niche_id=str(niche_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"))


@router.post("/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/publish")
async def publish_niche_questionnaire_draft(
    niche_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.publish_niche_questionnaire_draft(
        admin_id=admin_id, niche_id=str(niche_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"), message="Combined questionnaire published")


@router.post("/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard")
async def discard_niche_questionnaire_draft(
    niche_id: uuid.UUID,
    version_id: uuid.UUID,
    admin_id: uuid.UUID = Depends(require_permission("review_catalog.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.discard_niche_questionnaire_draft(
        admin_id=admin_id, niche_id=str(niche_id), version_id=str(version_id)
    )
    return success_response(data=result.get("data"), message="Draft discarded")


# ------------------------------------------------------------------- Business context
# Verified: PUT /api/v1/internal/review/businesses/{id}/context (review-service
# app/api/v1/internal/business_context.py). No GET exists upstream — not
# proxied; an admin can set a new SUPER_ADMIN version but cannot read the
# currently-active one back through this API (documented gap).
@router.put("/businesses/{business_id}/context")
async def set_business_context(
    business_id: uuid.UUID,
    payload: ReviewBusinessContextIn,
    admin_id: uuid.UUID = Depends(require_permission("review_context.manage")),
    service: ReviewAdminService = Depends(get_review_admin_service),
) -> dict:
    result = await service.set_business_context(
        admin_id=admin_id,
        business_id=str(business_id),
        content=payload.model_dump(exclude_unset=True),
    )
    return success_response(data=result.get("data"), message="Super-admin business context saved")
