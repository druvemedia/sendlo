"""Shared RC-3 test seeding helpers (rollback `db_session` scope).

Builds on the RC-2 helpers: a business with a published questionnaire, a
rated session on either route, and — for the review-collection path — a
session already driven to `QUESTIONNAIRE_COMPLETED` through the real
`QuestionnaireService`.
"""

import uuid

from app.core.config import get_settings
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.questionnaire_service import AnswerInput, QuestionnaireService
from tests._rc2_helpers import seed_google_session


def _questionnaire_service(db):
    return QuestionnaireService(
        settings=get_settings(),
        campaign_repo=CampaignRepository(db),
        location_repo=LocationRepository(db),
        business_repo=BusinessRepository(db),
        session_repo=ReviewSessionRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        catalog_repo=CatalogRepository(db),
        offering_repo=BusinessServiceRepository(db),
        session_q_repo=SessionQuestionnaireRepository(db),
    )


def _answers_for(summary: dict) -> list[AnswerInput]:
    out: list[AnswerInput] = []
    for q in summary["questions"]:
        if not q["is_required"]:
            continue
        if q["kind"] == "TEXT":
            out.append(AnswerInput(question_id=uuid.UUID(q["id"]), text="It was great"))
        else:
            out.append(
                AnswerInput(
                    question_id=uuid.UUID(q["id"]),
                    option_ids=[uuid.UUID(q["options"][0]["id"])],
                )
            )
    return out


async def drive_to_questionnaire_completed(db, campaign, *, service_ids, rating: int = 5):
    """Rate (GOOGLE), select the given services, answer every required
    question, and complete — leaving the session in `QUESTIONNAIRE_COMPLETED`.
    Returns the refreshed session."""
    svc = _questionnaire_service(db)
    session = await seed_google_session(db, campaign, rating=rating)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=service_ids
    )
    await svc.submit_answers(
        campaign.public_token,
        session_token=session.session_token,
        answers=_answers_for(summary),
    )
    await svc.complete(campaign.public_token, session_token=session.session_token)
    await db.refresh(session)
    return session
