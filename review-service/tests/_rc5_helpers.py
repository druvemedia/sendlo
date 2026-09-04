"""Shared RC-5 test helpers (rollback `db_session` scope).

Builds on the RC-4 helpers: drive a GOOGLE session to a current
successfully-generated review, then construct a `HandoffService`.
"""

from app.core.config import get_settings
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.review_handoff_repository import ReviewHandoffRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.review_handoff_service import HandoffService
from tests._rc4_helpers import RecordingGenerator, drive_to_review_collected, make_service


async def drive_to_review_generated(
    db, campaign, *, service_ids, rating: int = 5, words: str | None = None, generator=None
):
    kwargs = {}
    if words is not None:
        kwargs["words"] = words
    session = await drive_to_review_collected(
        db, campaign, service_ids=service_ids, rating=rating, **kwargs
    )
    gen_svc = make_service(db, generator=generator or RecordingGenerator())
    await gen_svc.generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    await db.refresh(session)
    return session


async def regenerate_current(db, campaign, session):
    await make_service(db, generator=RecordingGenerator()).generate(
        campaign.public_token, session_token=session.session_token, regenerate=True
    )


async def edit_current_review(db, campaign, session, text: str):
    await make_service(db, generator=RecordingGenerator()).save_edit(
        campaign.public_token, session_token=session.session_token, text=text
    )


def make_handoff_service(db, *, settings=None) -> HandoffService:
    return HandoffService(
        settings=settings or get_settings(),
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        review_collection_repo=ReviewCollectionRepository(db),
        generated_review_repo=GeneratedReviewRepository(db),
        handoff_repo=ReviewHandoffRepository(db),
    )
