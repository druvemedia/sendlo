"""`/api/v1/r/{public_token}/review/{copy,redirect,handoff}` — RC-5 public
copy + Google-redirect surface.

No JWT. IP rate-limited (`handoff_rate_limit`, its own scope). Same
`public_token`-in-path / `session_token`-in-body convention as the rest of
the public flow. Served on Nginx's `sendlo.one` vhost.

  POST /review/copy      — returns the finished (effective) review text and
                           records that a copy happened
  POST /review/redirect  — returns the campaign's configured Google review
                           URL as JSON; the client navigates (no HTTP 302)
  GET  /review/handoff   — the session's copy / redirect state

**Sendlo does not submit the review to Google.** Only valid for a GOOGLE /
4-5 star session in state REVIEW_COLLECTED with a current successfully
generated review; redirect additionally requires a configured URL.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_review_handoff_service, handoff_rate_limit
from app.schemas.review_handoff_public import (
    CopyReviewRequest,
    CopyReviewResponse,
    HandoffStateResponse,
    RedirectReviewRequest,
    RedirectReviewResponse,
)
from app.services.review_handoff_service import HandoffService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/r", dependencies=[Depends(handoff_rate_limit)])


@router.post("/{public_token}/review/copy")
async def copy_review(
    public_token: str,
    payload: CopyReviewRequest,
    service: HandoffService = Depends(get_review_handoff_service),
) -> dict:
    """Return the finished review text (the customer's edit if present,
    otherwise the AI text) and record the copy. Only valid on a GOOGLE
    session in state REVIEW_COLLECTED with a current generated review.
    Emits `review.review_copied` on every successful call."""
    result = await service.mark_copied(public_token, session_token=payload.session_token)
    return success_response(
        data=CopyReviewResponse(
            effective_text=result.effective_text,
            char_count=len(result.effective_text),
            source=result.source,
            copied_at=result.row.copied_at,
            copy_count=result.row.copy_count,
        ).model_dump(mode="json"),
        message="Review ready to copy",
    )


@router.post("/{public_token}/review/redirect")
async def redirect_review(
    public_token: str,
    payload: RedirectReviewRequest,
    service: HandoffService = Depends(get_review_handoff_service),
) -> dict:
    """Return the campaign's configured Google review URL as JSON and
    record the handoff. The client performs the navigation — this endpoint
    never issues an HTTP redirect and never submits anything to Google.
    Requires a configured URL (409 otherwise). Emits
    `review.google_redirected` on every successful call."""
    result = await service.mark_redirected(public_token, session_token=payload.session_token)
    return success_response(
        data=RedirectReviewResponse(
            google_review_url=result.google_review_url,
            redirected_at=result.row.redirected_at,
            redirect_count=result.row.redirect_count,
        ).model_dump(mode="json"),
        message="Google review link ready",
    )


@router.get("/{public_token}/review/handoff")
async def get_handoff(
    public_token: str,
    session_token: str,
    service: HandoffService = Depends(get_review_handoff_service),
) -> dict:
    """The session's copy / redirect state, for page reload / UI restore."""
    state = await service.get_state(public_token, session_token=session_token)
    row = state.row
    return success_response(
        data=HandoffStateResponse(
            copied=bool(row and row.copied_at),
            copied_at=row.copied_at if row else None,
            copy_count=row.copy_count if row else 0,
            redirected=bool(row and row.redirected_at),
            redirected_at=row.redirected_at if row else None,
            redirect_count=row.redirect_count if row else 0,
            google_review_url_available=state.google_review_url_available,
        ).model_dump(mode="json")
    )
