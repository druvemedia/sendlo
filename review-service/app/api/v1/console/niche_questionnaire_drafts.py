"""`/api/v1/review/businesses/{business_id}/questionnaire-drafts`
— creator-JWT AI generation for a **per-business override of the niche's
combined (RC-8) questionnaire**. The niche-level sibling of
`console/questionnaire_drafts.py` — same generation engine
(`QuestionnaireDraftService`), same DRAFT-then-publish discipline. No
`service_id` in the path: a business has exactly one niche
(`Business.niche_id`), so the niche is implied by the business, unlike the
admin/internal niche routes which need an explicit `niche_id`.

This is how "the existing business-level questionnaire override can
coexist with the niche-level combined questionnaire" (product decision):
an owner never has to configure anything to get a working combined
questionnaire (the niche's global one applies automatically — see
`QuestionnaireService.select_services`); this lets an owner who *wants*
to customize it override it for their business only, exactly the same
opt-in shape the per-service override already has.

The AI runs here at configuration time only. Publishing a draft creates a
business-scoped PUBLISHED version; it can never modify the niche's global
template.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_questionnaire_draft_service
from app.schemas.questionnaire_draft import (
    DiscardDraftResponse,
    DraftListResponse,
    GenerateOwnerDraftRequest,
    PublishDraftResponse,
    published_response_from_version,
    response_from_version,
    summary_from_version,
)
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")

_BASE = "/businesses/{business_id}/questionnaire-drafts"
_PUBLISHED = "/businesses/{business_id}/questionnaire"


@router.post(_BASE)
async def generate_draft(
    business_id: uuid.UUID,
    payload: GenerateOwnerDraftRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version = await service.generate_owner_niche_draft(
        user_id=user_id, business_id=business_id, objective=payload.objective
    )
    _, questions = await service.get_owner_niche_draft(
        user_id=user_id, business_id=business_id, version_id=version.id
    )
    return success_response(
        data=response_from_version(version, questions, business_id=business_id).model_dump(mode="json"),
        message="Questionnaire draft generated",
    )


@router.get(_BASE)
async def list_drafts(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    drafts = await service.list_owner_niche_drafts(user_id=user_id, business_id=business_id)
    return success_response(
        data=DraftListResponse(
            drafts=[summary_from_version(v, business_id=business_id) for v in drafts]
        ).model_dump(mode="json")
    )


@router.get(_BASE + "/{version_id}")
async def get_draft(
    business_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version, questions = await service.get_owner_niche_draft(
        user_id=user_id, business_id=business_id, version_id=version_id
    )
    return success_response(data=response_from_version(version, questions, business_id=business_id).model_dump(mode="json"))


@router.get(_PUBLISHED)
async def get_published_questionnaire(
    business_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    """The currently PUBLISHED combined questionnaire a new customer
    session under this business would be pinned to right now, regardless
    of which/how many services get selected. 404 if the niche has no
    combined questionnaire configured yet (legacy per-service fallback
    applies instead — see `QuestionnaireService`)."""
    result = await service.get_owner_niche_published(user_id=user_id, business_id=business_id)
    if result is None:
        raise NotFoundException("No published combined questionnaire for this niche yet")
    version, questions, is_business_override = result
    return success_response(
        data=published_response_from_version(
            version, questions, is_business_override=is_business_override
        ).model_dump(mode="json")
    )


@router.post(_BASE + "/{version_id}/publish")
async def publish_draft(
    business_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.publish_owner_niche_draft(
        user_id=user_id, business_id=business_id, version_id=version_id
    )
    return success_response(
        data=PublishDraftResponse(**result).model_dump(mode="json"),
        message="Questionnaire published",
    )


@router.post(_BASE + "/{version_id}/discard")
async def discard_draft(
    business_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.discard_owner_niche_draft(
        user_id=user_id, business_id=business_id, version_id=version_id
    )
    return success_response(
        data=DiscardDraftResponse(**result).model_dump(mode="json"),
        message="Draft discarded",
    )
