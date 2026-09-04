"""Shared RC-6 test helpers (rollback `db_session` scope).

Drives sessions through the full RC-2..RC-5 funnel and lets a test pin the
analytic anchor timestamps of a whole session chain to an exact instant so
UTC day-boundary behaviour can be asserted.
"""

import uuid

from sqlalchemy import select, update

from app.core.config import get_settings
from app.models.generated_review import GeneratedReview
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_handoff import ReviewHandoff
from app.repositories.analytics_repository import AnalyticsRepository
from app.repositories.business_repository import BusinessRepository
from app.services.analytics_service import AnalyticsService
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc3_helpers import drive_to_questionnaire_completed
from tests._rc4_helpers import RecordingGenerator, drive_to_review_collected, make_service
from tests._rc5_helpers import edit_current_review, make_handoff_service


async def seed(db, *, enabled=("haircut", "nails"), user_id=None):
    user_id = user_id or uuid.uuid4()
    niche, services = await seed_beauty_salon(db)
    biz, loc, campaign = await seed_business_ready(
        db, niche_id=niche.id, enabled_service_ids=[services[s].id for s in enabled], user_id=user_id
    )
    return biz, loc, campaign, services, user_id


def analytics_svc(db) -> AnalyticsService:
    return AnalyticsService(
        settings=get_settings(),
        business_repo=BusinessRepository(db),
        analytics_repo=AnalyticsRepository(db),
    )


async def drive_full(
    db,
    campaign,
    *,
    service_ids,
    rating: int = 5,
    stop_after: str = "redirected",  # started|rated|questionnaire|collected|generated|edited|copied|redirected
):
    """Drive one session as far as `stop_after`. Returns the session."""
    if rating < 4:
        session = await seed_google_session(db, campaign, rating=rating)  # PRIVATE route
        return session
    if stop_after == "started":
        from datetime import timedelta

        from app.repositories.review_session_repository import ReviewSessionRepository
        from app.services.tokens import new_session_token
        from sendlo_shared.utils import utcnow

        return await ReviewSessionRepository(db).create(
            campaign_id=campaign.id,
            session_token=new_session_token(),
            expires_at=utcnow() + timedelta(hours=24),
            device=None,
            referrer=None,
            ip_hash=None,
        )
    if stop_after == "rated":
        return await seed_google_session(db, campaign, rating=rating)
    if stop_after == "questionnaire":
        return await drive_to_questionnaire_completed(db, campaign, service_ids=service_ids, rating=rating)

    session = await drive_to_review_collected(db, campaign, service_ids=service_ids, rating=rating)
    if stop_after == "collected":
        return session
    await make_service(db, generator=RecordingGenerator()).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    if stop_after == "generated":
        return session
    if stop_after == "edited":
        await edit_current_review(db, campaign, session, "My edited version of the review text.")
        return session
    handoff = make_handoff_service(db)
    await handoff.mark_copied(campaign.public_token, session_token=session.session_token)
    if stop_after == "copied":
        return session
    await handoff.mark_redirected(campaign.public_token, session_token=session.session_token)
    return session


async def set_session_time(db, session, when):
    """Pin every RC-6 analytic anchor timestamp for this session's whole
    chain to `when` (UTC datetime)."""
    from app.models.review_session import ReviewSession

    await db.execute(
        update(ReviewSession)
        .where(ReviewSession.id == session.id)
        .values(
            started_at=when,
            rated_at=when,
            questionnaire_completed_at=when,
            completed_at=when,
            created_at=when,
        )
    )
    for model in (ReviewCollection, PrivateFeedback):
        await db.execute(
            update(model).where(model.session_id == session.id).values(submitted_at=when, created_at=when)
        )
    await db.execute(
        update(GeneratedReview)
        .where(GeneratedReview.session_id == session.id)
        .values(created_at=when, succeeded_at=when, edited_at=when)
    )
    await db.execute(
        update(ReviewHandoff)
        .where(ReviewHandoff.session_id == session.id)
        .values(created_at=when, copied_at=when, redirected_at=when)
    )
    await db.flush()


async def outbox_names(db, campaign_id):
    from app.models.review_outbox import ReviewOutbox

    return list(
        await db.scalars(
            select(ReviewOutbox.event_name).where(
                ReviewOutbox.payload["campaign_id"].astext == str(campaign_id)
            )
        )
    )
