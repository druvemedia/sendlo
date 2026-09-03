"""`/api/v1/r/{public_token}/...` — RC-3 public completion surface.

No JWT. IP rate-limited (`completion_rate_limit`, its own scope). Same
`public_token`-in-path / `session_token`-in-body convention as RC-1's
rating route and RC-2's questionnaire routes. Served on Nginx's
`sendlo.one` vhost.

  POST /feedback  — the 1-3 star (PRIVATE) route's terminal step
  POST /words     — the 4-5 star (GOOGLE) route's terminal step

Both are idempotent once the session is terminal (RC3-B): a replay returns
the existing state with `already_submitted` / `already_collected` set and
emits no second event.
"""

from fastapi import APIRouter, Depends

from app.api.deps import completion_rate_limit, get_completion_service
from app.schemas.completion_public import (
    SubmitPrivateFeedbackRequest,
    SubmitPrivateFeedbackResponse,
    SubmitWordsRequest,
    SubmitWordsResponse,
)
from app.services.completion_service import CompletionService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/r", dependencies=[Depends(completion_rate_limit)])


@router.post("/{public_token}/feedback")
async def submit_private_feedback(
    public_token: str,
    payload: SubmitPrivateFeedbackRequest,
    service: CompletionService = Depends(get_completion_service),
) -> dict:
    """Record the customer's private feedback. Only valid on a 1-3 star
    (PRIVATE) session in state `RATED`. No Google URL is returned. Emits
    `review.private_feedback_submitted` on first submission only."""
    result = await service.submit_private_feedback(
        public_token, session_token=payload.session_token, text=payload.text
    )
    return success_response(
        data=SubmitPrivateFeedbackResponse(
            state=result.session.state.value,
            already_submitted=result.already_submitted,
            submitted_at=result.submitted_at,
        ).model_dump(mode="json"),
        message="Feedback recorded",
    )


@router.post("/{public_token}/words")
async def submit_words(
    public_token: str,
    payload: SubmitWordsRequest,
    service: CompletionService = Depends(get_completion_service),
) -> dict:
    """Record the customer's own words. Only valid on a 4-5 star (GOOGLE)
    session in state `QUESTIONNAIRE_COMPLETED`. The words are stored
    verbatim as customer-authored source content. Selected services /
    pinned questionnaire versions / answer counts are taken from the
    session's RC-2 record, never from the request. Emits
    `review.review_collected` on first submission only."""
    result = await service.submit_words(
        public_token, session_token=payload.session_token, text=payload.text
    )
    return success_response(
        data=SubmitWordsResponse(
            state=result.session.state.value,
            already_collected=result.already_collected,
            google_review_url=result.google_review_url,
            submitted_at=result.submitted_at,
        ).model_dump(mode="json"),
        message="Review recorded",
    )
