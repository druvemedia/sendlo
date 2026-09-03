"""`/api/v1/r/{public_token}/...` — RC-2 public questionnaire surface.

No JWT. IP rate-limited (`questionnaire_rate_limit`). Same
`public_token`-in-path / `session_token`-in-body convention as RC-1's
rating route. Served on Nginx's `sendlo.one` vhost.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_questionnaire_service, questionnaire_rate_limit
from app.schemas.questionnaire_public import (
    CompleteQuestionnaireRequest,
    CompleteQuestionnaireResponse,
    PublicServiceItem,
    PublicServiceListResponse,
    QuestionnaireResponse,
    SelectServicesRequest,
    SubmitAnswersRequest,
)
from app.services.questionnaire_service import AnswerInput, QuestionnaireService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/r", dependencies=[Depends(questionnaire_rate_limit)])


@router.get("/{public_token}/services")
async def list_services(
    public_token: str,
    service: QuestionnaireService = Depends(get_questionnaire_service),
) -> dict:
    """The catalog services this campaign's business currently offers. No
    session needed. 404 unknown token / 410 deactivated, same as landing."""
    services = await service.list_services(public_token)
    payload = PublicServiceListResponse(
        services=[
            PublicServiceItem(
                id=s.id, slug=s.slug, name=s.name, description=s.description, position=s.position
            )
            for s in services
        ]
    )
    return success_response(data=payload.model_dump(mode="json"))


@router.post("/{public_token}/services")
async def select_services(
    public_token: str,
    payload: SelectServicesRequest,
    service: QuestionnaireService = Depends(get_questionnaire_service),
) -> dict:
    """Pick the service(s) used. Only valid on a 4-5 star (GOOGLE) session
    that has not started answering yet. Pins each service's published
    questionnaire version to the session. Emits `review.service_selected`."""
    summary = await service.select_services(
        public_token, session_token=payload.session_token, service_ids=payload.service_ids
    )
    return success_response(
        data=QuestionnaireResponse.model_validate(summary).model_dump(mode="json"),
        message="Services selected",
    )


@router.get("/{public_token}/questionnaire")
async def get_questionnaire(
    public_token: str,
    session_token: str,
    service: QuestionnaireService = Depends(get_questionnaire_service),
) -> dict:
    """The pinned questions for the session's selected services, with any
    answers already given and how many required questions remain."""
    summary = await service.get_questionnaire(public_token, session_token=session_token)
    return success_response(data=QuestionnaireResponse.model_validate(summary).model_dump(mode="json"))


@router.post("/{public_token}/answers")
async def submit_answers(
    public_token: str,
    payload: SubmitAnswersRequest,
    service: QuestionnaireService = Depends(get_questionnaire_service),
) -> dict:
    """Upsert one or more answers. Each is validated against the session's
    pinned questions; a question from another service/version/business is
    rejected. Emits `review.question_answered` the first time each question
    is answered."""
    summary = await service.submit_answers(
        public_token,
        session_token=payload.session_token,
        answers=[
            AnswerInput(question_id=a.question_id, option_ids=a.option_ids, text=a.text)
            for a in payload.answers
        ],
    )
    return success_response(
        data=QuestionnaireResponse.model_validate(summary).model_dump(mode="json"),
        message="Answers recorded",
    )


@router.post("/{public_token}/questionnaire/complete")
async def complete_questionnaire(
    public_token: str,
    payload: CompleteQuestionnaireRequest,
    service: QuestionnaireService = Depends(get_questionnaire_service),
) -> dict:
    """Finish the questionnaire. Every required question across the selected
    services must have a valid answer. Idempotent once complete. Emits
    `review.questionnaire_completed`."""
    outcome = await service.complete(public_token, session_token=payload.session_token)
    return success_response(
        data=CompleteQuestionnaireResponse(
            state=outcome.session.state.value,
            already_complete=outcome.already_complete,
            google_review_url=outcome.google_review_url,
        ).model_dump(mode="json"),
        message="Questionnaire complete",
    )
