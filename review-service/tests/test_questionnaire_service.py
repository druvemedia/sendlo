"""Service-layer tests for `QuestionnaireService` — the RC-2 public flow,
its state-machine extension, dynamic (data-driven) question resolution,
answer validation, version pinning, and events.

Run against the real migrated `review` schema via the rollback
`db_session` fixture. No HTTP, no Redis.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.models.enums import SessionState
from app.models.review_outbox import ReviewOutbox
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.catalog_service import CatalogService
from app.services.questionnaire_service import AnswerInput, QuestionnaireService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session

pytestmark = pytest.mark.asyncio


def _svc(db):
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


async def _outbox(db, campaign_id):
    stmt = (
        select(ReviewOutbox)
        .where(ReviewOutbox.payload["campaign_id"].astext == str(campaign_id))
        .order_by(ReviewOutbox.created_at)
    )
    return list(await db.scalars(stmt))


def _answers_for(summary: dict) -> list[AnswerInput]:
    """Build a valid answer for every required question in a summary."""
    out = []
    for q in summary["questions"]:
        if not q["is_required"]:
            continue
        if q["kind"] == "TEXT":
            out.append(AnswerInput(question_id=uuid.UUID(q["id"]), text="It was great"))
        elif q["kind"] == "SINGLE_SELECT":
            out.append(
                AnswerInput(
                    question_id=uuid.UUID(q["id"]),
                    option_ids=[uuid.UUID(q["options"][0]["id"])],
                )
            )
        else:  # MULTI_SELECT
            out.append(
                AnswerInput(
                    question_id=uuid.UUID(q["id"]),
                    option_ids=[uuid.UUID(q["options"][0]["id"])],
                )
            )
    return out


# ----------------------------------------------------------------------
# list_services
# ----------------------------------------------------------------------
async def test_list_services_returns_only_the_businesss_enabled_services(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id, services["nails"].id]
    )
    out = await _svc(db_session).list_services(campaign.public_token)
    assert {s.slug for s in out} == {"haircut", "nails"}


async def test_list_services_empty_when_no_niche_or_none_enabled(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[]
    )
    assert await _svc(db_session).list_services(campaign.public_token) == []


async def _service_without_questionnaire(db, *, niche_id, slug="waxing"):
    """A catalog service that exists and is active but has no question set /
    published version at all."""
    return await CatalogRepository(db).create_service(
        niche_id=niche_id, slug=slug, name=slug.title(), description=None, position=99
    )


async def test_list_services_hides_a_service_without_a_published_questionnaire(db_session):
    niche, services = await seed_beauty_salon(db_session)
    bare = await _service_without_questionnaire(db_session, niche_id=niche.id)
    _, _, campaign = await seed_business_ready(
        db_session,
        niche_id=niche.id,
        enabled_service_ids=[services["haircut"].id, bare.id],
    )
    out = await _svc(db_session).list_services(campaign.public_token)
    assert {s.slug for s in out} == {"haircut"}  # `waxing` is hidden


async def test_selecting_a_service_without_a_published_questionnaire_is_rejected(db_session):
    niche, services = await seed_beauty_salon(db_session)
    bare = await _service_without_questionnaire(db_session, niche_id=niche.id)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id, bare.id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    with pytest.raises(NotFoundException):
        await svc.select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[bare.id]
        )
    # nothing was persisted for that session
    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert rows == []


async def test_selected_service_rows_always_carry_a_non_null_pinned_version(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session,
        niche_id=niche.id,
        enabled_service_ids=[services["haircut"].id, services["nails"].id],
    )
    session = await seed_google_session(db_session, campaign)
    await _svc(db_session).select_services(
        campaign.public_token,
        session_token=session.session_token,
        service_ids=[services["haircut"].id, services["nails"].id],
    )
    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert len(rows) == 2
    assert all(r.question_set_version_id is not None for r in rows)


async def test_db_rejects_a_selected_service_row_with_a_null_pin(db_session):
    """The NOT NULL column is the schema-level backstop for the rule."""
    from sqlalchemy.exc import IntegrityError

    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    with pytest.raises(IntegrityError):
        await SessionQuestionnaireRepository(db_session).add_selected_service(
            session_id=session.id,
            service_id=services["haircut"].id,
            question_set_version_id=None,  # type: ignore[arg-type]
            position=0,
        )


# ----------------------------------------------------------------------
# The dynamic-questionnaire proof
# ----------------------------------------------------------------------
async def test_selected_service_drives_the_question_set_with_no_conditional_code(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session,
        niche_id=niche.id,
        enabled_service_ids=[s.id for s in services.values()],
    )
    svc = _svc(db_session)

    prompts = {}
    for slug in ("haircut", "hair-colour", "nails"):
        session = await seed_google_session(db_session, campaign)
        summary = await svc.select_services(
            campaign.public_token,
            session_token=session.session_token,
            service_ids=[services[slug].id],
        )
        prompts[slug] = [q["prompt"] for q in summary["questions"]]

    assert prompts["haircut"] != prompts["hair-colour"] != prompts["nails"]
    assert prompts["haircut"] != prompts["nails"]
    # Sanity: the seed's own distinct first questions surfaced.
    assert "How did you feel about the final result?" in prompts["haircut"]
    assert "What colour service did you have?" in prompts["hair-colour"]
    assert "Which nail service did you choose?" in prompts["nails"]


# ----------------------------------------------------------------------
# Full happy path + events
# ----------------------------------------------------------------------
async def test_full_flow_select_answer_complete_emits_events(db_session):
    niche, services = await seed_beauty_salon(db_session)
    biz, loc, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)

    summary = await svc.select_services(
        campaign.public_token,
        session_token=session.session_token,
        service_ids=[services["haircut"].id],
    )
    assert summary["state"] == SessionState.SERVICE_SELECTED.value
    assert summary["required_remaining"] >= 1

    summary = await svc.submit_answers(
        campaign.public_token,
        session_token=session.session_token,
        answers=_answers_for(summary),
    )
    assert summary["state"] == SessionState.ANSWERING.value
    assert summary["required_remaining"] == 0

    outcome = await svc.complete(campaign.public_token, session_token=session.session_token)
    assert outcome.session.state is SessionState.QUESTIONNAIRE_COMPLETED
    assert outcome.session.questionnaire_completed_at is not None
    assert outcome.already_complete is False
    assert outcome.google_review_url == "https://g.page/skyra"

    names = [r.event_name for r in await _outbox(db_session, campaign.id)]
    assert names.count("review.service_selected") == 1
    assert names.count("review.question_answered") >= 1
    assert names.count("review.questionnaire_completed") == 1
    completed = [r for r in await _outbox(db_session, campaign.id) if r.event_name == "review.questionnaire_completed"][0]
    assert completed.payload["business_id"] == str(biz.id)
    assert completed.payload["session_id"] == str(session.id)


async def test_complete_is_idempotent_and_does_not_re_emit(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["nails"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["nails"].id]
    )
    await svc.submit_answers(
        campaign.public_token, session_token=session.session_token, answers=_answers_for(summary)
    )
    await svc.complete(campaign.public_token, session_token=session.session_token)
    again = await svc.complete(campaign.public_token, session_token=session.session_token)
    assert again.already_complete is True

    names = [r.event_name for r in await _outbox(db_session, campaign.id)]
    assert names.count("review.questionnaire_completed") == 1


async def test_resubmitting_the_same_answer_is_deterministic_and_event_free(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    answers = _answers_for(summary)
    await svc.submit_answers(campaign.public_token, session_token=session.session_token, answers=answers)
    await svc.submit_answers(campaign.public_token, session_token=session.session_token, answers=answers)

    answered_events = [
        r for r in await _outbox(db_session, campaign.id) if r.event_name == "review.question_answered"
    ]
    # One per required question, not doubled by the resubmit.
    assert len(answered_events) == sum(1 for q in summary["questions"] if q["is_required"])


# ----------------------------------------------------------------------
# State-machine enforcement
# ----------------------------------------------------------------------
async def test_private_route_cannot_enter_the_questionnaire(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign, rating=2)  # PRIVATE
    with pytest.raises(ConflictException):
        await _svc(db_session).select_services(
            campaign.public_token,
            session_token=session.session_token,
            service_ids=[services["haircut"].id],
        )


async def test_cannot_select_services_before_rating(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    # A session that has not been rated yet (state STARTED, route None).
    repo = ReviewSessionRepository(db_session)
    from app.services.tokens import new_session_token

    session = await repo.create(
        campaign_id=campaign.id,
        session_token=new_session_token(),
        expires_at=utcnow() + timedelta(hours=24),
        device=None,
        referrer=None,
        ip_hash=None,
    )
    with pytest.raises(ConflictException):
        await _svc(db_session).select_services(
            campaign.public_token,
            session_token=session.session_token,
            service_ids=[services["haircut"].id],
        )


async def test_cannot_answer_before_selecting_a_service(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=uuid.uuid4(), text="hi")],
        )


async def test_cannot_change_services_after_answering_starts(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session,
        niche_id=niche.id,
        enabled_service_ids=[services["haircut"].id, services["nails"].id],
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    await svc.submit_answers(
        campaign.public_token, session_token=session.session_token, answers=_answers_for(summary)
    )
    with pytest.raises(ConflictException):
        await svc.select_services(
            campaign.public_token,
            session_token=session.session_token,
            service_ids=[services["nails"].id],
        )


async def test_complete_rejected_while_required_questions_unanswered(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    with pytest.raises(ConflictException):
        await svc.complete(campaign.public_token, session_token=session.session_token)


async def test_expired_session_is_410_and_inactive_campaign_is_410(db_session):
    niche, services = await seed_beauty_salon(db_session)
    biz, loc, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    with pytest.raises(SessionExpiredError):
        await _svc(db_session).select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
        )

    fresh = await seed_google_session(db_session, campaign)
    campaign.is_active = False
    await db_session.flush()
    with pytest.raises(CampaignInactiveError):
        await _svc(db_session).select_services(
            campaign.public_token, session_token=fresh.session_token, service_ids=[services["haircut"].id]
        )


# ----------------------------------------------------------------------
# Answer validation
# ----------------------------------------------------------------------
async def test_question_from_another_service_is_rejected(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session,
        niche_id=niche.id,
        enabled_service_ids=[services["haircut"].id, services["nails"].id],
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    # Select haircut only.
    await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    # A question that belongs to the Nails set (published, but not pinned).
    repo = CatalogRepository(db_session)
    nails_v = await repo.get_published_version_for_service(services["nails"].id)
    nails_q = (await repo.list_questions_for_versions([nails_v.id]))[0]
    with pytest.raises(NotFoundException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=nails_q.id, option_ids=[nails_q.options[0].id])],
        )


async def test_answer_type_and_option_validation(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    single = next(q for q in summary["questions"] if q["kind"] == "SINGLE_SELECT")
    text_q = next(q for q in summary["questions"] if q["kind"] == "TEXT")
    qid_single = uuid.UUID(single["id"])
    qid_text = uuid.UUID(text_q["id"])
    good_opt = uuid.UUID(single["options"][0]["id"])

    # single-select with two options
    with pytest.raises(ValidationException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=qid_single, option_ids=[good_opt, uuid.uuid4()])],
        )
    # single-select with a foreign option id
    with pytest.raises(ValidationException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=qid_single, option_ids=[uuid.uuid4()])],
        )
    # text answer sent to a choice question
    with pytest.raises(ValidationException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=qid_single, text="should not be text")],
        )
    # empty text
    with pytest.raises(ValidationException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=qid_text, text="   ")],
        )


async def test_text_answer_length_limit_enforced(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    text_q = next(q for q in summary["questions"] if q["kind"] == "TEXT")
    limit = text_q["max_length"] or get_settings().answer_text_max_length
    with pytest.raises(ValidationException):
        await svc.submit_answers(
            campaign.public_token,
            session_token=session.session_token,
            answers=[AnswerInput(question_id=uuid.UUID(text_q["id"]), text="x" * (limit + 1))],
        )


# ----------------------------------------------------------------------
# Version pinning
# ----------------------------------------------------------------------
async def test_in_progress_session_keeps_its_pinned_version_after_catalog_change(db_session):
    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary_before = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    pinned_prompts = sorted(q["prompt"] for q in summary_before["questions"])

    # Publish a completely different v2 for haircut.
    await CatalogService(catalog_repo=CatalogRepository(db_session)).upsert_catalog(
        niche={"slug": "beauty-salon", "name": "Beauty Salon"},
        services=[
            {
                "slug": "haircut",
                "name": "Haircut",
                "question_set": {
                    "name": "Haircut v2",
                    "questions": [{"kind": "TEXT", "prompt": "totally different v2 question"}],
                },
            }
        ],
    )

    summary_after = await svc.get_questionnaire(
        campaign.public_token, session_token=session.session_token
    )
    assert sorted(q["prompt"] for q in summary_after["questions"]) == pinned_prompts
    assert "totally different v2 question" not in {q["prompt"] for q in summary_after["questions"]}
