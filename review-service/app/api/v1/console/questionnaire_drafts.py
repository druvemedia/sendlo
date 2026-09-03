"""`/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts`
— creator-JWT AI questionnaire draft generation for a **per-business**
questionnaire override.

The AI runs here at configuration time only. Publishing a draft creates a
business-scoped PUBLISHED version; it can never modify the global catalog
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
    response_from_version,
    summary_from_version,
)
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/review")

_BASE = "/businesses/{business_id}/services/{service_id}/questionnaire-drafts"


@router.post(_BASE)
async def generate_draft(
    business_id: uuid.UUID,
    service_id: uuid.UUID,
    payload: GenerateOwnerDraftRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version = await service.generate_owner_draft(
        user_id=user_id,
        business_id=business_id,
        service_id=service_id,
        objective=payload.objective,
    )
    _, questions = await service.get_owner_draft(
        user_id=user_id, business_id=business_id, service_id=service_id, version_id=version.id
    )
    return success_response(
        data=response_from_version(version, questions, business_id=business_id).model_dump(mode="json"),
        message="Questionnaire draft generated",
    )


@router.get(_BASE)
async def list_drafts(
    business_id: uuid.UUID,
    service_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    drafts = await service.list_owner_drafts(
        user_id=user_id, business_id=business_id, service_id=service_id
    )
    return success_response(
        data=DraftListResponse(
            drafts=[summary_from_version(v, business_id=business_id) for v in drafts]
        ).model_dump(mode="json")
    )


@router.get(_BASE + "/{version_id}")
async def get_draft(
    business_id: uuid.UUID,
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version, questions = await service.get_owner_draft(
        user_id=user_id, business_id=business_id, service_id=service_id, version_id=version_id
    )
    return success_response(data=response_from_version(version, questions, business_id=business_id).model_dump(mode="json"))


@router.post(_BASE + "/{version_id}/publish")
async def publish_draft(
    business_id: uuid.UUID,
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.publish_owner_draft(
        user_id=user_id, business_id=business_id, service_id=service_id, version_id=version_id
    )
    return success_response(
        data=PublishDraftResponse(**result).model_dump(mode="json"),
        message="Questionnaire published",
    )


@router.post(_BASE + "/{version_id}/discard")
async def discard_draft(
    business_id: uuid.UUID,
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.discard_owner_draft(
        user_id=user_id, business_id=business_id, service_id=service_id, version_id=version_id
    )
    return success_response(
        data=DiscardDraftResponse(**result).model_dump(mode="json"),
        message="Draft discarded",
    )
