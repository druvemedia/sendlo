"""Shared GAP-3/4/5 test helpers (rollback `db_session` scope).

`drive_to_private_feedback` fills the one gap the existing RC-* helpers
leave: none of them actually submit PRIVATE-branch feedback text (only
`seed_google_session(rating<4)` gets a session to RATED on that branch).
"""

from app.core.config import get_settings
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.private_feedback_repository import PrivateFeedbackRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.completion_service import CompletionService
from tests._rc2_helpers import seed_google_session

_DEFAULT_FEEDBACK = (
    "The wait was much longer than expected and nobody explained why. Please "
    "improve front-desk communication."
)


def completion_service(db) -> CompletionService:
    return CompletionService(
        settings=get_settings(),
        session=db,
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
        catalog_repo=CatalogRepository(db),
        private_feedback_repo=PrivateFeedbackRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
    )


async def drive_to_private_feedback(db, campaign, *, rating: int = 2, text: str = _DEFAULT_FEEDBACK):
    """A PRIVATE-branch (1-3 star) session with feedback actually
    submitted — `PRIVATE_FEEDBACK_SUBMITTED`, a real `PrivateFeedback` row."""
    session = await seed_google_session(db, campaign, rating=rating)
    await completion_service(db).submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text=text
    )
    await db.refresh(session)
    return session
