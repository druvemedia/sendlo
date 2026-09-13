"""Service-layer tests for `CompletionService` — the RC-3 terminal steps
of the review-session state machine: private feedback (1-3 / PRIVATE) and
review collection (4-5 / GOOGLE).

Run against the real migrated `review` schema via the rollback
`db_session` fixture. No HTTP, no Redis.
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.db.session import database
from app.models.enums import SessionState
from app.models.private_feedback import PrivateFeedback
from app.models.review_collection import ReviewCollection
from app.models.review_outbox import ReviewOutbox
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
from app.services.tokens import new_session_token
from sendlo_shared.exceptions import ConflictException, ValidationException
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc3_helpers import drive_to_questionnaire_completed

pytestmark = pytest.mark.asyncio


def _svc(db) -> CompletionService:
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


async def _outbox(db, campaign_id):
    stmt = (
        select(ReviewOutbox)
        .where(ReviewOutbox.payload["campaign_id"].astext == str(campaign_id))
        .order_by(ReviewOutbox.created_at)
    )
    return list(await db.scalars(stmt))


async def _seed(db, *, enabled=("haircut", "nails")):
    niche, services = await seed_beauty_salon(db)
    biz, loc, campaign = await seed_business_ready(
        db, niche_id=niche.id, enabled_service_ids=[services[s].id for s in enabled]
    )
    return biz, loc, campaign, services


# ----------------------------------------------------------------------
# Private feedback — happy paths
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [1, 2, 3])
async def test_private_feedback_valid_for_each_low_rating(db_session, rating):
    biz, loc, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=rating)

    result = await _svc(db_session).submit_private_feedback(
        campaign.public_token,
        session_token=session.session_token,
        text="  The staff seemed rushed and I waited 40 minutes.  ",
    )
    assert result.already_submitted is False
    assert result.session.state is SessionState.PRIVATE_FEEDBACK_SUBMITTED
    assert result.session.completed_at is not None

    row = await PrivateFeedbackRepository(db_session).get_by_session_id(session.id)
    assert row is not None
    # `.strip()` only — internal text preserved, ends trimmed.
    assert row.feedback_text == "The staff seemed rushed and I waited 40 minutes."
    assert row.feedback_char_count == len(row.feedback_text)
    assert row.rating == rating
    assert row.business_id == biz.id
    assert row.location_id == loc.id
    assert row.campaign_id == campaign.id


async def test_private_feedback_preserves_internal_whitespace_and_casing(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)
    raw = "\n  Line one.\n\n  LINE two — messy   spacing kept.\n  "
    await _svc(db_session).submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text=raw
    )
    row = await PrivateFeedbackRepository(db_session).get_by_session_id(session.id)
    assert row.feedback_text == raw.strip()
    assert "LINE two — messy   spacing kept." in row.feedback_text


async def test_private_feedback_emits_exactly_one_content_free_event(db_session):
    biz, loc, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=1)
    await _svc(db_session).submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text="not great"
    )
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.private_feedback_submitted"]
    assert len(events) == 1
    payload = events[0].payload
    assert payload["business_id"] == str(biz.id)
    assert payload["location_id"] == str(loc.id)
    assert payload["session_id"] == str(session.id)
    assert payload["rating"] == 1
    assert payload["text_length"] == len("not great")
    assert "feedback_text" not in payload and "text" not in payload


# ----------------------------------------------------------------------
# Private feedback — rejections
# ----------------------------------------------------------------------
async def test_private_feedback_rejected_for_google_route(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)  # GOOGLE
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text="hi"
        )
    assert await PrivateFeedbackRepository(db_session).get_by_session_id(session.id) is None


async def test_private_feedback_rejected_before_a_rating(db_session):
    _, _, campaign, _ = await _seed(db_session)
    repo = ReviewSessionRepository(db_session)
    session = await repo.create(
        campaign_id=campaign.id,
        session_token=new_session_token(),
        expires_at=utcnow() + timedelta(hours=24),
        device=None,
        referrer=None,
        ip_hash=None,
    )
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text="hi"
        )


async def test_private_feedback_unknown_session_is_404(db_session):
    _, _, campaign, _ = await _seed(db_session)
    with pytest.raises(Exception) as exc:  # NotFoundException
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token="nope-not-real", text="hi"
        )
    assert exc.type.__name__ == "NotFoundException"


async def test_private_feedback_expired_session_is_410(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    with pytest.raises(SessionExpiredError):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text="hi"
        )


async def test_private_feedback_inactive_campaign_is_410(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)
    campaign.is_active = False
    await db_session.flush()
    with pytest.raises(CampaignInactiveError):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text="hi"
        )


@pytest.mark.parametrize("bad", ["", "   ", "\n\t  "])
async def test_private_feedback_empty_text_is_422(db_session, bad):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=3)
    with pytest.raises(ValidationException):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text=bad
        )
    assert await PrivateFeedbackRepository(db_session).get_by_session_id(session.id) is None


async def test_private_feedback_over_limit_is_422(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=3)
    limit = get_settings().private_feedback_text_max_length
    with pytest.raises(ValidationException):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=session.session_token, text="x" * (limit + 1)
        )


# ----------------------------------------------------------------------
# Private feedback — idempotency
# ----------------------------------------------------------------------
async def test_private_feedback_duplicate_is_idempotent_no_second_row_or_event(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)
    svc = _svc(db_session)
    first = await svc.submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text="first feedback"
    )
    again = await svc.submit_private_feedback(
        campaign.public_token, session_token=session.session_token, text="a different second try"
    )
    assert first.already_submitted is False
    assert again.already_submitted is True
    assert again.session.state is SessionState.PRIVATE_FEEDBACK_SUBMITTED

    rows = list(
        await db_session.scalars(
            select(PrivateFeedback).where(PrivateFeedback.session_id == session.id)
        )
    )
    assert len(rows) == 1
    assert rows[0].feedback_text == "first feedback"  # the replay body was ignored

    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.private_feedback_submitted"]
    assert len(events) == 1


async def test_private_feedback_db_uniqueness_backstop(db_session):
    biz, loc, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)
    repo = PrivateFeedbackRepository(db_session)
    await repo.create(
        session_id=session.id,
        campaign_id=campaign.id,
        location_id=loc.id,
        business_id=biz.id,
        rating=2,
        feedback_text="one",
    )
    with pytest.raises(IntegrityError):
        await repo.create(
            session_id=session.id,
            campaign_id=campaign.id,
            location_id=loc.id,
            business_id=biz.id,
            rating=2,
            feedback_text="two",
        )


# ----------------------------------------------------------------------
# Review collection — happy paths
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [4, 5])
async def test_review_collection_valid_for_each_high_rating(db_session, rating):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id], rating=rating
    )
    result = await _svc(db_session).submit_words(
        campaign.public_token,
        session_token=session.session_token,
        text="  Rohan gave me the best haircut I've had in years.  ",
    )
    assert result.already_collected is False
    assert result.session.state is SessionState.REVIEW_COLLECTED
    assert result.session.completed_at is not None
    assert result.google_review_url == "https://g.page/skyra"

    row = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert row is not None
    assert row.customer_words == "Rohan gave me the best haircut I've had in years."
    assert row.customer_words_char_count == len(row.customer_words)
    assert row.rating == rating
    assert row.business_id == biz.id
    assert row.location_id == loc.id
    assert row.campaign_id == campaign.id


async def test_review_collection_preserves_words_exactly(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["nails"].id]
    )
    raw = "  Great!\n\nAsked for gel — they had  MANY  colours.\nWill come back.  "
    await _svc(db_session).submit_words(
        campaign.public_token, session_token=session.session_token, text=raw
    )
    row = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert row.customer_words == raw.strip()
    assert "MANY  colours" in row.customer_words


async def test_review_collection_event_uses_server_side_pinned_data(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session,
        campaign,
        service_ids=[services["haircut"].id, services["nails"].id],
    )
    await _svc(db_session).submit_words(
        campaign.public_token, session_token=session.session_token, text="loved everything"
    )

    sq = SessionQuestionnaireRepository(db_session)
    selected = await sq.list_selected_services(session.id)
    expected_service_ids = {str(s.service_id) for s in selected}
    expected_version_ids = {str(s.question_set_version_id) for s in selected}
    answered = len(await sq.list_answers(session.id))

    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_collected"]
    assert len(events) == 1
    payload = events[0].payload
    assert set(payload["service_ids"]) == expected_service_ids
    assert set(payload["question_set_version_ids"]) == expected_version_ids
    assert payload["answered_count"] == answered
    assert payload["question_count"] >= answered
    assert payload["rating"] == 5
    assert payload["words_length"] == len("loved everything")
    assert payload["business_id"] == str(biz.id)
    assert "customer_words" not in payload and "text" not in payload


# ----------------------------------------------------------------------
# Review collection — rejections
# ----------------------------------------------------------------------
async def test_review_collection_rejected_for_private_route(db_session):
    _, _, campaign, _ = await _seed(db_session)
    session = await seed_google_session(db_session, campaign, rating=2)  # PRIVATE
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=session.session_token, text="hi"
        )
    assert await ReviewCollectionRepository(db_session).get_by_session_id(session.id) is None


async def test_review_collection_rejected_before_questionnaire_complete(db_session):
    _, _, campaign, services = await _seed(db_session)
    # rated GOOGLE but no service selected / questionnaire not completed
    session = await seed_google_session(db_session, campaign, rating=5)
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=session.session_token, text="too early"
        )
    assert await ReviewCollectionRepository(db_session).get_by_session_id(session.id) is None


async def test_review_collection_rejected_while_answering(db_session):
    from app.services.questionnaire_service import AnswerInput

    from tests._rc3_helpers import _questionnaire_service

    _, _, campaign, services = await _seed(db_session)
    q = _questionnaire_service(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)
    summary = await q.select_services(
        campaign.public_token,
        session_token=session.session_token,
        service_ids=[services["haircut"].id],
    )
    # answer just one required question -> state ANSWERING, not COMPLETED
    first_required = next(x for x in summary["questions"] if x["is_required"])
    ans = (
        AnswerInput(question_id=uuid.UUID(first_required["id"]), text="ok")
        if first_required["kind"] == "TEXT"
        else AnswerInput(
            question_id=uuid.UUID(first_required["id"]),
            option_ids=[uuid.UUID(first_required["options"][0]["id"])],
        )
    )
    await q.submit_answers(
        campaign.public_token, session_token=session.session_token, answers=[ans]
    )
    await db_session.refresh(session)
    assert session.state is SessionState.ANSWERING
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=session.session_token, text="not done yet"
        )


async def test_review_collection_expired_session_is_410(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    with pytest.raises(SessionExpiredError):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=session.session_token, text="hi"
        )


async def test_review_collection_unknown_session_is_404(db_session):
    _, _, campaign, _ = await _seed(db_session)
    with pytest.raises(Exception) as exc:
        await _svc(db_session).submit_words(
            campaign.public_token, session_token="nope-not-real", text="hi"
        )
    assert exc.type.__name__ == "NotFoundException"


async def test_review_collection_over_limit_is_422(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    limit = get_settings().review_words_max_length
    with pytest.raises(ValidationException):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=session.session_token, text="x" * (limit + 1)
        )
    assert await ReviewCollectionRepository(db_session).get_by_session_id(session.id) is None


@pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
async def test_review_collection_empty_words_is_optional_and_stores_null(db_session, blank):
    """Step 3 free text is optional — the structured questionnaire answers
    already ground the AI review. Blank input must succeed and persist
    `customer_words=None` (genuinely absent), never `""`."""
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    result = await _svc(db_session).submit_words(
        campaign.public_token, session_token=session.session_token, text=blank
    )
    assert result.already_collected is False
    row = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert row.customer_words is None
    assert row.customer_words_char_count == 0


async def test_review_collection_short_words_are_accepted(db_session):
    """A few words (not a full sentence) is exactly the intended input
    shape for Step 3 now — must not be rejected."""
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _svc(db_session).submit_words(
        campaign.public_token, session_token=session.session_token, text="Great haircut"
    )
    row = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert row.customer_words == "Great haircut"
    assert row.customer_words_char_count == len("Great haircut")


# ----------------------------------------------------------------------
# Review collection — idempotency
# ----------------------------------------------------------------------
async def test_review_collection_duplicate_is_idempotent_no_second_row_or_event(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = _svc(db_session)
    first = await svc.submit_words(
        campaign.public_token, session_token=session.session_token, text="my honest words"
    )
    again = await svc.submit_words(
        campaign.public_token, session_token=session.session_token, text="totally different words"
    )
    assert first.already_collected is False
    assert again.already_collected is True
    assert again.google_review_url == "https://g.page/skyra"

    rows = list(
        await db_session.scalars(
            select(ReviewCollection).where(ReviewCollection.session_id == session.id)
        )
    )
    assert len(rows) == 1
    assert rows[0].customer_words == "my honest words"

    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_collected"]
    assert len(events) == 1


async def test_review_collection_db_uniqueness_backstop(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    repo = ReviewCollectionRepository(db_session)
    await repo.create(
        session_id=session.id,
        campaign_id=campaign.id,
        location_id=loc.id,
        business_id=biz.id,
        rating=5,
        customer_words="one",
    )
    with pytest.raises(IntegrityError):
        await repo.create(
            session_id=session.id,
            campaign_id=campaign.id,
            location_id=loc.id,
            business_id=biz.id,
            rating=5,
            customer_words="two",
        )


# ----------------------------------------------------------------------
# State machine — one machine, no bypass
# ----------------------------------------------------------------------
async def test_terminal_states_are_reached_and_not_repeated(db_session):
    _, _, campaign, services = await _seed(db_session)

    pf_session = await seed_google_session(db_session, campaign, rating=1)
    r1 = await _svc(db_session).submit_private_feedback(
        campaign.public_token, session_token=pf_session.session_token, text="meh"
    )
    r2 = await _svc(db_session).submit_private_feedback(
        campaign.public_token, session_token=pf_session.session_token, text="meh again"
    )
    assert (r1.session.state, r2.session.state) == (
        SessionState.PRIVATE_FEEDBACK_SUBMITTED,
        SessionState.PRIVATE_FEEDBACK_SUBMITTED,
    )

    rc_session = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    r3 = await _svc(db_session).submit_words(
        campaign.public_token, session_token=rc_session.session_token, text="good"
    )
    r4 = await _svc(db_session).submit_words(
        campaign.public_token, session_token=rc_session.session_token, text="good again"
    )
    assert (r3.session.state, r4.session.state) == (
        SessionState.REVIEW_COLLECTED,
        SessionState.REVIEW_COLLECTED,
    )


async def test_wrong_flow_cannot_bypass_server_state(db_session):
    """A PRIVATE session can never reach `/words`; a GOOGLE session that
    finished the questionnaire can never reach `/feedback`."""
    _, _, campaign, services = await _seed(db_session)

    private_session = await seed_google_session(db_session, campaign, rating=2)
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_words(
            campaign.public_token, session_token=private_session.session_token, text="x"
        )

    google_done = await drive_to_questionnaire_completed(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    with pytest.raises(ConflictException):
        await _svc(db_session).submit_private_feedback(
            campaign.public_token, session_token=google_done.session_token, text="x"
        )


# ----------------------------------------------------------------------
# RC-8: genuine concurrent submission (real, independent DB transactions
# racing on the DB backstop — NOT the rollback `db_session` fixture, which
# is one connection/transaction and cannot produce a real race). Same
# "own `asyncio.run` loop, real committed database, dispose before the
# loop closes" posture as `test_outbox_publisher.py` / the RC-7 worker
# tests, since this needs the module-singleton `database` engine's
# connection pool to hand out two genuinely separate connections.
# ----------------------------------------------------------------------
@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_concurrent_private_feedback_submission_is_race_safe():
    async def impl():
        async with database.session_scope() as seed_session:
            biz, loc, campaign, _ = await _seed(seed_session)
            rs = await seed_google_session(seed_session, campaign, rating=2)
            token, session_token, session_id = (
                campaign.public_token,
                rs.session_token,
                rs.id,
            )

        async def _submit(text):
            async with database.session_scope() as s:
                return await _svc(s).submit_private_feedback(
                    token, session_token=session_token, text=text
                )

        r1, r2 = await asyncio.gather(
            _submit("first attempt"), _submit("second attempt")
        )

        async with database.session_scope() as check:
            rows = list(
                await check.scalars(
                    select(PrivateFeedback).where(PrivateFeedback.session_id == session_id)
                )
            )
            events = [
                row
                for row in await _outbox(check, campaign.id)
                if row.event_name == "review.private_feedback_submitted"
            ]
        await database.dispose()
        return r1, r2, rows, events

    r1, r2, rows, events = asyncio.run(impl())

    # Exactly one row, exactly one event, no matter which of the two
    # concurrent callers happened to win.
    assert len(rows) == 1
    assert len(events) == 1
    # Both callers succeeded (no IntegrityError escaped, no 500-equivalent
    # exception) and exactly one of them is the actual submission.
    flags = sorted([r1.already_submitted, r2.already_submitted])
    assert flags == [False, True]
    winner, loser = (r1, r2) if r1.already_submitted is False else (r2, r1)
    assert winner.session.state is SessionState.PRIVATE_FEEDBACK_SUBMITTED
    assert loser.session.state is SessionState.PRIVATE_FEEDBACK_SUBMITTED
    assert loser.submitted_at == winner.submitted_at


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_concurrent_review_words_submission_is_race_safe():
    async def impl():
        async with database.session_scope() as seed_session:
            biz, loc, campaign, services = await _seed(seed_session)

        async with database.session_scope() as seed_session2:
            rs = await drive_to_questionnaire_completed(
                seed_session2, campaign, service_ids=[services["haircut"].id]
            )
            token, session_token, session_id = (
                campaign.public_token,
                rs.session_token,
                rs.id,
            )

        async def _submit(text):
            async with database.session_scope() as s:
                return await _svc(s).submit_words(
                    token, session_token=session_token, text=text
                )

        r1, r2 = await asyncio.gather(
            _submit("first words"), _submit("second words")
        )

        async with database.session_scope() as check:
            rows = list(
                await check.scalars(
                    select(ReviewCollection).where(ReviewCollection.session_id == session_id)
                )
            )
            events = [
                row
                for row in await _outbox(check, campaign.id)
                if row.event_name == "review.review_collected"
            ]
        await database.dispose()
        return r1, r2, rows, events

    r1, r2, rows, events = asyncio.run(impl())

    assert len(rows) == 1
    assert len(events) == 1
    flags = sorted([r1.already_collected, r2.already_collected])
    assert flags == [False, True]
    winner, loser = (r1, r2) if r1.already_collected is False else (r2, r1)
    assert winner.session.state is SessionState.REVIEW_COLLECTED
    assert loser.session.state is SessionState.REVIEW_COLLECTED
    assert loser.submitted_at == winner.submitted_at
    assert loser.google_review_url == winner.google_review_url
