"""The public review-collection flow — no authentication, IP rate-limited
at the route layer.

This service owns the review-session state machine. Every transition is
decided here on the server; the client only ever supplies a rating value,
never a state. It also enqueues the RC-1 funnel events
(`review.page_viewed`, `review.session_started`, `review.rating_selected`)
onto the transactional outbox in the same DB transaction as the write that
produced them.
"""

from dataclasses import dataclass
from datetime import timedelta

from app.core.config import Settings
from app.core.exceptions import SessionExpiredError
from app.models.enums import GOOGLE_ROUTE_MIN_RATING, ReviewRoute, SessionSource, SessionState
from app.models.review_session import ReviewSession
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.campaign_resolver import CampaignContext, load_flow_session, resolve_active_campaign
from app.services.tokens import hash_ip, new_session_token
from sendlo_shared.event_bus import (
    ReviewPageViewedEvent,
    ReviewRatingSelectedEvent,
    ReviewSessionStartedEvent,
)
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow

__all__ = ["CampaignContext", "CollectorService", "RatingOutcome"]


@dataclass
class RatingOutcome:
    session: ReviewSession
    google_review_url: str | None


class CollectorService:
    def __init__(
        self,
        *,
        settings: Settings,
        campaign_repo: CampaignRepository,
        location_repo: LocationRepository,
        business_repo: BusinessRepository,
        session_repo: ReviewSessionRepository,
        outbox_repo: ReviewOutboxRepository,
    ) -> None:
        self._settings = settings
        self._campaigns = campaign_repo
        self._locations = location_repo
        self._businesses = business_repo
        self._sessions = session_repo
        self._outbox = outbox_repo

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    async def _resolve_active(self, public_token: str) -> CampaignContext:
        return await resolve_active_campaign(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            public_token=public_token,
        )

    # ------------------------------------------------------------------
    # Flow
    # ------------------------------------------------------------------
    async def view_page(
        self, public_token: str, *, device: str | None, referrer: str | None, ip: str | None
    ) -> CampaignContext:
        ctx = await self._resolve_active(public_token)
        await self._outbox.enqueue(
            ReviewPageViewedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                public_token=public_token,
                device=device,
                referrer=referrer,
            )
        )
        return ctx

    async def start_session(
        self, public_token: str, *, device: str | None, referrer: str | None, ip: str | None,
        source: SessionSource | None = None,
    ) -> tuple[CampaignContext, ReviewSession]:
        ctx = await self._resolve_active(public_token)
        session = await self._sessions.create(
            campaign_id=ctx.campaign.id,
            session_token=new_session_token(),
            expires_at=utcnow() + timedelta(hours=self._settings.session_ttl_hours),
            device=device,
            referrer=referrer,
            ip_hash=hash_ip(ip, salt=self._settings.ip_hash_salt),
            source=source.value if source is not None else None,
        )
        await self._outbox.enqueue(
            ReviewSessionStartedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                device=device,
                referrer=referrer,
            )
        )
        return ctx, session

    async def submit_rating(
        self, public_token: str, *, session_token: str, rating: int
    ) -> RatingOutcome:
        ctx = await self._resolve_active(public_token)

        session = await self._sessions.get_by_token(session_token)
        if session is None or session.campaign_id != ctx.campaign.id:
            raise NotFoundException("Review session not found")
        if session.expires_at <= utcnow():
            raise SessionExpiredError()
        if session.state is not SessionState.STARTED:
            # A rating was already recorded — the client cannot re-POST a
            # different value to jump the state machine.
            raise ConflictException("A rating has already been recorded for this session")
        if not isinstance(rating, int) or not (1 <= rating <= 5):
            raise ValidationException("Rating must be an integer from 1 to 5")

        route = ReviewRoute.GOOGLE if rating >= GOOGLE_ROUTE_MIN_RATING else ReviewRoute.PRIVATE
        await self._sessions.apply_rating(session, rating=rating, route=route, rated_at=utcnow())

        await self._outbox.enqueue(
            ReviewRatingSelectedEvent(
                business_id=str(ctx.business.id),
                location_id=str(ctx.location.id),
                campaign_id=str(ctx.campaign.id),
                session_id=str(session.id),
                rating=rating,
                route=route.value,
            )
        )

        return RatingOutcome(
            session=session,
            google_review_url=ctx.effective_google_review_url if route is ReviewRoute.GOOGLE else None,
        )

    # ------------------------------------------------------------------
    # GAP-6: universal, read-only session-state read
    # ------------------------------------------------------------------
    async def get_session(
        self, public_token: str, *, session_token: str
    ) -> tuple[CampaignContext, ReviewSession]:
        """The authoritative current state of a session, for ANY branch or
        stage — no state gating, no mutation. Reuses `load_flow_session`,
        the exact same resolution + guards every other flow-session read
        (RC-2/RC-3/RC-4/RC-5) already shares: unknown/deactivated token
        (404/410 via `resolve_active_campaign`), a session missing or bound
        to a different campaign (404), or a session past `expires_at`
        (410). Nothing here writes to the database."""
        return await load_flow_session(
            settings=self._settings,
            campaign_repo=self._campaigns,
            location_repo=self._locations,
            business_repo=self._businesses,
            session_repo=self._sessions,
            public_token=public_token,
            session_token=session_token,
        )
