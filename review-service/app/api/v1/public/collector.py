"""`/api/v1/r/*` — the public review-collection surface.

No JWT. Every route is rate-limited by client IP (`build_rate_limit_dependency`,
fixed-window). Served on Nginx's `sendlo.one` vhost in production.
"""

from fastapi import APIRouter, Depends, Request

from app.api.deps import (
    get_collector_service,
    public_landing_rate_limit,
    rating_rate_limit,
    session_create_rate_limit,
    session_read_rate_limit,
)
from app.models.enums import GOOGLE_ROUTE_MIN_RATING, ReviewRoute, SessionSource
from app.schemas.public import (
    PublicBusinessInfo,
    PublicLandingResponse,
    PublicLocationInfo,
    SessionStateResponse,
    StartSessionRequest,
    StartSessionResponse,
    SubmitRatingRequest,
    SubmitRatingResponse,
)
from app.services.collector_service import CollectorService
from sendlo_shared.responses import success_response

router = APIRouter(prefix="/r")


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("/{public_token}", dependencies=[Depends(public_landing_rate_limit)])
async def landing(
    public_token: str,
    request: Request,
    service: CollectorService = Depends(get_collector_service),
) -> dict:
    """Resolve a campaign's public page. 404 if the token is unknown, 410
    if the campaign (or its location/business) is deactivated. Emits
    `review.page_viewed`."""
    ctx = await service.view_page(
        public_token,
        device=request.query_params.get("device"),
        referrer=request.headers.get("referer"),
        ip=_client_ip(request),
    )
    payload = PublicLandingResponse(
        public_token=ctx.campaign.public_token,
        campaign_name=ctx.campaign.name,
        business=PublicBusinessInfo(
            name=ctx.business.name,
            niche=ctx.business.niche,
            logo_url=ctx.business.logo_url,
            welcome_image_url=ctx.business.welcome_image_url,
        ),
        location=PublicLocationInfo(name=ctx.location.name, area_served=ctx.location.area_served),
        google_route_min_rating=GOOGLE_ROUTE_MIN_RATING,
    )
    return success_response(data=payload.model_dump(mode="json"))


@router.post("/{public_token}/session", dependencies=[Depends(session_create_rate_limit)])
async def start_session(
    public_token: str,
    request: Request,
    payload: StartSessionRequest | None = None,
    service: CollectorService = Depends(get_collector_service),
) -> dict:
    """Begin a review session. Returns the `session_token` the client holds
    for the rest of the flow. Emits `review.session_started`."""
    payload = payload or StartSessionRequest()
    _, session = await service.start_session(
        public_token,
        device=payload.device,
        referrer=payload.referrer or request.headers.get("referer"),
        ip=_client_ip(request),
        source=SessionSource.parse(payload.source),
    )
    return success_response(
        data=StartSessionResponse(session_token=session.session_token, state=session.state).model_dump(
            mode="json"
        ),
        message="Review session started",
    )


@router.get("/{public_token}/session", dependencies=[Depends(session_read_rate_limit)])
async def get_session(
    public_token: str,
    session_token: str,
    service: CollectorService = Depends(get_collector_service),
) -> dict:
    """GAP-6 — the authoritative current state of a session, for any
    branch (GOOGLE/PRIVATE) and any stage (before rating, mid-questionnaire,
    after private feedback, after review collection, terminal). Read-only:
    never advances or otherwise mutates the session. The collector uses
    this to recover the correct screen after a refresh instead of relying
    on client-side storage; once it knows the state it fetches that
    stage's own detail from the existing dedicated endpoint
    (`.../questionnaire`, `.../review`, `.../review/handoff`) as needed.

    Same token/session guards as every other flow-session read: 404 for an
    unknown token or a session token not bound to this campaign, 410 for a
    deactivated campaign or an expired session."""
    ctx, session = await service.get_session(public_token, session_token=session_token)
    google_url = ctx.effective_google_review_url if session.route is ReviewRoute.GOOGLE else None
    return success_response(
        data=SessionStateResponse(
            state=session.state,
            rating=session.rating,
            route=session.route,
            google_review_url=google_url,
        ).model_dump(mode="json")
    )


@router.post("/{public_token}/rating", dependencies=[Depends(rating_rate_limit)])
async def submit_rating(
    public_token: str,
    payload: SubmitRatingRequest,
    service: CollectorService = Depends(get_collector_service),
) -> dict:
    """Record the customer's star rating. The server decides the route
    (`GOOGLE` for 4-5, `PRIVATE` for 1-3); a second rating for the same
    session is rejected with 409. Emits `review.rating_selected`."""
    outcome = await service.submit_rating(
        public_token, session_token=payload.session_token, rating=payload.rating
    )
    return success_response(
        data=SubmitRatingResponse(
            state=outcome.session.state,
            rating=outcome.session.rating,
            route=outcome.session.route,
            google_review_url=outcome.google_review_url,
        ).model_dump(mode="json"),
        message="Rating recorded",
    )
