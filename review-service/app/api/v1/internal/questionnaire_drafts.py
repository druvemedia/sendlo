"""`/api/v1/internal/review/catalog/services/{service_id}/questionnaire-drafts`
— admin-service-proxied AI generation for the **global** catalog
questionnaire of a service.

Gated by `ADMIN_SERVICE_CREDENTIAL`, no public Nginx location. Config-time
only. Publishing a draft creates a new global PUBLISHED version, archiving
the previous one; in-progress sessions keep their pinned version.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_questionnaire_draft_service
from app.schemas.questionnaire_draft import (
    DiscardDraftResponse,
    DraftListResponse,
    GenerateAdminDraftRequest,
    PublishDraftResponse,
    response_from_version,
    summary_from_version,
)
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")

_BASE = "/review/catalog/services/{service_id}/questionnaire-drafts"


@router.post(_BASE)
async def generate_draft(
    service_id: uuid.UUID,
    payload: GenerateAdminDraftRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version = await service.generate_admin_draft(
        admin_id=caller.admin_user_id,
        service_id=service_id,
        context=payload.context.model_dump(exclude_unset=True),
        objective=payload.objective,
    )
    _, questions = await service.get_admin_draft(
        admin_id=caller.admin_user_id, service_id=service_id, version_id=version.id
    )
    return success_response(
        data=response_from_version(version, questions, business_id=None).model_dump(mode="json"),
        message="Global questionnaire draft generated",
    )


@router.get(_BASE)
async def list_drafts(
    service_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    drafts = await service.list_admin_drafts(admin_id=caller.admin_user_id, service_id=service_id)
    return success_response(
        data=DraftListResponse(
            drafts=[summary_from_version(v, business_id=None) for v in drafts]
        ).model_dump(mode="json")
    )


@router.get(_BASE + "/{version_id}")
async def get_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    version, questions = await service.get_admin_draft(
        admin_id=caller.admin_user_id, service_id=service_id, version_id=version_id
    )
    return success_response(data=response_from_version(version, questions, business_id=None).model_dump(mode="json"))


@router.post(_BASE + "/{version_id}/publish")
async def publish_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.publish_admin_draft(
        admin_id=caller.admin_user_id, service_id=service_id, version_id=version_id
    )
    return success_response(
        data=PublishDraftResponse(**result).model_dump(mode="json"),
        message="Global questionnaire published",
    )


@router.post(_BASE + "/{version_id}/discard")
async def discard_draft(
    service_id: uuid.UUID,
    version_id: uuid.UUID,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: QuestionnaireDraftService = Depends(get_questionnaire_draft_service),
) -> dict:
    result = await service.discard_admin_draft(
        admin_id=caller.admin_user_id, service_id=service_id, version_id=version_id
    )
    return success_response(
        data=DiscardDraftResponse(**result).model_dump(mode="json"),
        message="Draft discarded",
    )
