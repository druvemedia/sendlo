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
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.models.business import Business
from app.models.campaign import Campaign
from app.models.enums import GOOGLE_ROUTE_MIN_RATING, ReviewRoute, SessionState
from app.models.location import Location
from app.models.review_session import ReviewSession
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.tokens import hash_ip, new_session_token
from sendlo_shared.event_bus import (
    ReviewPageViewedEvent,
    ReviewRatingSelectedEvent,
    ReviewSessionStartedEvent,
)
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow


@dataclass
class CampaignContext:
    campaign: Campaign
    location: Location
    business: Business
    effective_google_review_url: str | None
    public_review_url: str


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
        campaign = await self._campaigns.get_by_public_token(public_token)
        if campaign is None:
            raise NotFoundException("Review page not found")

        location = await self._locations.get_by_id(campaign.location_id)
        business = (
            await self._businesses.get_by_id(location.business_id) if location is not None else None
        )
        if location is None or business is None:
            # A campaign whose parents were hard-deleted — treat as gone,
            # not as a 500.
            raise CampaignInactiveError()

        if not (campaign.is_active and location.is_active and business.is_active):
            raise CampaignInactiveError()

        effective_url = campaign.google_review_url or location.google_review_url
        base = self._settings.public_base_url.rstrip("/")
        return CampaignContext(
            campaign=campaign,
            location=location,
            business=business,
            effective_google_review_url=effective_url,
            public_review_url=f"{base}/r/{campaign.public_token}",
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
        self, public_token: str, *, device: str | None, referrer: str | None, ip: str | None
    ) -> tuple[CampaignContext, ReviewSession]:
        ctx = await self._resolve_active(public_token)
        session = await self._sessions.create(
            campaign_id=ctx.campaign.id,
            session_token=new_session_token(),
            expires_at=utcnow() + timedelta(hours=self._settings.session_ttl_hours),
            device=device,
            referrer=referrer,
            ip_hash=hash_ip(ip, salt=self._settings.ip_hash_salt),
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
