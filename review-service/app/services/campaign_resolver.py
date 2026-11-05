"""Shared resolution of a public campaign token to its
campaign/location/business, with the RC-1 active/inactive rules.

Extracted so both `CollectorService` (RC-1 rating flow) and
`QuestionnaireService` (RC-2) enforce exactly the same 404 (unknown token)
/ 410 (deactivated) semantics — one implementation, no drift.

Sendlo V1.1 (§5.7): it is also the single enforcement point for account
restriction on the public collector. A business whose owner has an open
account-deletion request reads as deactivated (410); if restriction state
cannot be established the page is temporarily unavailable (503) — never
silently served (fail closed; PO to confirm this customer-facing behaviour,
final audit §5.7.6 [Open]).
"""

from dataclasses import dataclass

from app.core.account_restriction import restriction_gate
from app.core.config import Settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.models.business import Business
from app.models.campaign import Campaign
from app.models.location import Location
from app.models.review_session import ReviewSession
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from sendlo_shared.account_restrictions import RestrictionState, RestrictionUnavailableException
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.utils import utcnow


@dataclass
class CampaignContext:
    campaign: Campaign
    location: Location
    business: Business
    effective_google_review_url: str | None
    public_review_url: str


async def resolve_active_campaign(
    *,
    settings: Settings,
    campaign_repo: CampaignRepository,
    location_repo: LocationRepository,
    business_repo: BusinessRepository,
    public_token: str,
) -> CampaignContext:
    campaign = await campaign_repo.get_by_public_token(public_token)
    if campaign is None:
        raise NotFoundException("Review page not found")

    location = await location_repo.get_by_id(campaign.location_id)
    business = (
        await business_repo.get_by_id(location.business_id) if location is not None else None
    )
    if location is None or business is None:
        # Parents hard-deleted — treat as gone, not a 500.
        raise CampaignInactiveError()

    if not (campaign.is_active and location.is_active and business.is_active):
        raise CampaignInactiveError()

    restriction = await restriction_gate.state(business.user_id)
    if restriction is RestrictionState.RESTRICTED:
        raise CampaignInactiveError()
    if restriction is RestrictionState.UNKNOWN:
        raise RestrictionUnavailableException()

    effective_url = campaign.google_review_url or location.google_review_url
    base = settings.public_base_url.rstrip("/")
    return CampaignContext(
        campaign=campaign,
        location=location,
        business=business,
        effective_google_review_url=effective_url,
        public_review_url=f"{base}/r/{campaign.public_token}",
    )


async def load_flow_session(
    *,
    settings: Settings,
    campaign_repo: CampaignRepository,
    location_repo: LocationRepository,
    business_repo: BusinessRepository,
    session_repo: ReviewSessionRepository,
    public_token: str,
    session_token: str,
) -> tuple[CampaignContext, ReviewSession]:
    """Resolve an active campaign AND load the review session that belongs
    to it, applying the shared public-flow guards:

      - unknown / deactivated token -> 404 / 410 (`resolve_active_campaign`)
      - session missing, or bound to a different campaign -> 404
      - session past `expires_at` -> 410

    One implementation so `QuestionnaireService` (RC-2) and
    `CompletionService` (RC-3) never drift on these semantics — same
    rationale as extracting `resolve_active_campaign` itself.
    """
    ctx = await resolve_active_campaign(
        settings=settings,
        campaign_repo=campaign_repo,
        location_repo=location_repo,
        business_repo=business_repo,
        public_token=public_token,
    )
    session = await session_repo.get_by_token(session_token)
    if session is None or session.campaign_id != ctx.campaign.id:
        raise NotFoundException("Review session not found")
    if session.expires_at <= utcnow():
        raise SessionExpiredError()
    return ctx, session
