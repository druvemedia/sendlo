"""`/api/v1/r/{public_token}/review*` — RC-4 public AI-review surface.

No JWT. IP rate-limited (`generation_rate_limit`, its own scope). Same
`public_token`-in-path / `session_token`-in-body convention as the rest of
the public flow. Served on Nginx's `sendlo.one` vhost.

  POST /review            — generate (idempotent: returns the current one
                            if it already exists)
  POST /review/regenerate — force a new attempt (subject to caps)
  GET  /review            — the current generated / edited review
  PUT  /review/text       — save an explicit customer edit of the current one

Only valid for a GOOGLE / 4-5 star session in state REVIEW_COLLECTED. An
AI failure returns 502 and never changes the session or the RC-3 record.
"""

from fastapi import APIRouter, Depends

from app.api.deps import generation_rate_limit, get_review_generation_service
from app.schemas.review_generation_public import (
    GeneratedReviewResponse,
    GenerateReviewRequest,
    ReviewPayload,
    SaveReviewEditRequest,
)
from app.services.review_generation_service import GenerationOutcome, ReviewGenerationService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/r", dependencies=[Depends(generation_rate_limit)])


def _payload(outcome: GenerationOutcome) -> GeneratedReviewResponse:
    review = None
    row = outcome.row
    if row is not None and row.generated_text is not None:
        effective = row.edited_text or row.generated_text
        review = ReviewPayload(
            generated_text=row.generated_text,
            edited_text=row.edited_text,
            effective_text=effective,
            char_count=len(effective or ""),
            provider=row.provider,
            model=row.model,
            created_at=row.succeeded_at or row.created_at,
            edited_at=row.edited_at,
        )
    return GeneratedReviewResponse(
        status=outcome.status,
        review=review,
        attempt=outcome.attempt,
        can_regenerate=outcome.can_regenerate,
        regenerations_remaining=outcome.regenerations_remaining,
        already_generated=outcome.already_generated,
    )


@router.post("/{public_token}/review")
async def generate_review(
    public_token: str,
    payload: GenerateReviewRequest,
    service: ReviewGenerationService = Depends(get_review_generation_service),
) -> dict:
    """Generate a polished review from the customer's collected experience.
    Idempotent — if a current generated review already exists it is
    returned unchanged (`already_generated: true`), with no provider call.
    Emits `review.review_generated` on a real attempt."""
    outcome = await service.generate(
        public_token, session_token=payload.session_token, regenerate=False
    )
    return success_response(
        data=_payload(outcome).model_dump(mode="json"),
        message="Review already generated" if outcome.already_generated else "Review generated",
    )


@router.post("/{public_token}/review/regenerate")
async def regenerate_review(
    public_token: str,
    payload: GenerateReviewRequest,
    service: ReviewGenerationService = Depends(get_review_generation_service),
) -> dict:
    """Force a fresh generation attempt. Subject to the per-session
    success cap and attempt ceiling. The previous attempt (and any edit on
    it) is retained. Emits `review.review_generated`."""
    outcome = await service.generate(
        public_token, session_token=payload.session_token, regenerate=True
    )
    return success_response(
        data=_payload(outcome).model_dump(mode="json"), message="Review regenerated"
    )


@router.get("/{public_token}/review")
async def get_review(
    public_token: str,
    session_token: str,
    service: ReviewGenerationService = Depends(get_review_generation_service),
) -> dict:
    """The current generated / edited review for the session, or
    `status: "none"` / `"failed"` if there is none yet."""
    outcome = await service.get_current(public_token, session_token=session_token)
    return success_response(data=_payload(outcome).model_dump(mode="json"))


@router.put("/{public_token}/review/text")
async def save_review_edit(
    public_token: str,
    payload: SaveReviewEditRequest,
    service: ReviewGenerationService = Depends(get_review_generation_service),
) -> dict:
    """Save an explicit customer edit of the current generated review.
    Stored separately from `generated_text`; the original AI text and the
    RC-3 customer words are untouched. Emits `review.review_edited` on the
    first edit of that attempt."""
    outcome = await service.save_edit(
        public_token, session_token=payload.session_token, text=payload.text
    )
    return success_response(
        data=_payload(outcome).model_dump(mode="json"), message="Edit saved"
    )
