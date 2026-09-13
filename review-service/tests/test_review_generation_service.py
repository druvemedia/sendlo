"""Service-layer tests for `ReviewGenerationService` (RC-4) — AI review
generation on the GOOGLE / 4-5 star route.

Run against the real migrated `review` schema via the rollback
`db_session` fixture, with an injected fake `ReviewGenerator`. No HTTP.
Real Redis is used for the concurrency-lock tests.
"""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import CampaignInactiveError, SessionExpiredError
from app.core.redis import redis_client
from app.models.enums import ContextSource, GeneratedReviewStatus, SessionState
from app.models.generated_review import GeneratedReview
from app.models.review_outbox import ReviewOutbox
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.generated_review_repository import GeneratedReviewRepository
from app.repositories.review_collection_repository import ReviewCollectionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    RateLimitException,
    ValidationException,
)
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc4_helpers import (
    EmptyTextGenerator,
    MalformedGenerator,
    NaturalLanguageGenerator,
    RaisingGenerator,
    RecordingGenerator,
    TimeoutGenerator,
    UngroundedGenerator,
    drive_to_review_collected,
    make_service,
)

pytestmark = pytest.mark.asyncio


async def _seed(db, *, enabled=("haircut", "nails")):
    niche, services = await seed_beauty_salon(db)
    biz, loc, campaign = await seed_business_ready(
        db, niche_id=niche.id, enabled_service_ids=[services[s].id for s in enabled]
    )
    return biz, loc, campaign, services


async def _outbox(db, campaign_id):
    stmt = (
        select(ReviewOutbox)
        .where(ReviewOutbox.payload["campaign_id"].astext == str(campaign_id))
        .order_by(ReviewOutbox.created_at)
    )
    return list(await db.scalars(stmt))


async def _rows(db, session_id):
    return list(
        await db.scalars(
            select(GeneratedReview)
            .where(GeneratedReview.session_id == session_id)
            .order_by(GeneratedReview.attempt)
        )
    )


# ----------------------------------------------------------------------
# Eligibility
# ----------------------------------------------------------------------
@pytest.mark.parametrize("rating", [4, 5])
async def test_generation_succeeds_for_google_route(db_session, rating):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id], rating=rating
    )
    gen = RecordingGenerator()
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert gen.calls == 1
    assert outcome.status == "ready"
    assert outcome.already_generated is False
    row = await GeneratedReviewRepository(db_session).get_current(session.id)
    assert row is not None
    assert row.status is GeneratedReviewStatus.SUCCEEDED
    assert row.is_current is True
    assert row.attempt == 1
    assert row.rating == rating
    assert row.generated_text and row.generated_text_char_count == len(row.generated_text)
    assert row.provider == "fake" and row.model == "fake-1"
    assert len(row.input_hash) == 64
    # session untouched
    assert session.state is SessionState.REVIEW_COLLECTED


async def test_private_route_cannot_generate(db_session):
    _, _, campaign, services = await _seed(db_session)
    # PRIVATE session that submitted feedback (terminal on that branch)
    session = await seed_google_session(db_session, campaign, rating=2)
    gen = RecordingGenerator()
    svc = make_service(db_session, generator=gen)
    with pytest.raises(ConflictException):
        await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    with pytest.raises(ConflictException):
        await svc.save_edit(campaign.public_token, session_token=session.session_token, text="x")
    with pytest.raises(ConflictException):
        await svc.get_current(campaign.public_token, session_token=session.session_token)
    assert gen.calls == 0


async def test_wrong_state_cannot_generate(db_session):
    _, _, campaign, services = await _seed(db_session)
    # GOOGLE rated but questionnaire not completed / words not submitted
    session = await seed_google_session(db_session, campaign, rating=5)
    gen = RecordingGenerator()
    with pytest.raises(ConflictException):
        await make_service(db_session, generator=gen).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    assert gen.calls == 0


async def test_unknown_token_and_session(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    with pytest.raises(NotFoundException):
        await svc.generate("not-a-real-token", session_token=session.session_token, regenerate=False)
    with pytest.raises(NotFoundException):
        await svc.generate(campaign.public_token, session_token="nope", regenerate=False)


async def test_expired_session_and_inactive_campaign(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    session.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    with pytest.raises(SessionExpiredError):
        await make_service(db_session, generator=RecordingGenerator()).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )

    fresh = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    campaign.is_active = False
    await db_session.flush()
    with pytest.raises(CampaignInactiveError):
        await make_service(db_session, generator=RecordingGenerator()).generate(
            campaign.public_token, session_token=fresh.session_token, regenerate=False
        )


# ----------------------------------------------------------------------
# Server-derived input
# ----------------------------------------------------------------------
async def test_input_is_server_derived_from_pinned_records(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session,
        campaign,
        service_ids=[services["haircut"].id, services["nails"].id],
        words="The stylist listened carefully and the result was exactly what I asked for.",
    )
    gen = RecordingGenerator()
    await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    inp = gen.last_input
    assert inp.rating == 5
    assert inp.business_name == biz.name
    assert inp.location_name == loc.name
    assert set(inp.services) == {services["haircut"].name, services["nails"].name}
    assert "The stylist listened carefully" in (inp.customer_words or "")
    assert inp.qa, "answered questions should be grounded"
    assert all(a.answer_text for a in inp.qa)
    assert inp.staff_name is None  # no staff support

    row = await GeneratedReviewRepository(db_session).get_current(session.id)
    selected = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    pinned = {str(s.question_set_version_id) for s in selected}
    assert {str(v) for v in row.question_set_version_ids} == pinned


async def test_generation_succeeds_with_no_customer_words(db_session):
    """Step 3 free text is optional. With none supplied, generation must
    still succeed, grounded only in the questionnaire answers — the removed
    redundant free-text question is not required either."""
    from app.repositories.business_repository import BusinessRepository
    from app.repositories.campaign_repository import CampaignRepository
    from app.repositories.catalog_repository import CatalogRepository
    from app.repositories.location_repository import LocationRepository
    from app.repositories.private_feedback_repository import PrivateFeedbackRepository
    from app.repositories.review_outbox_repository import ReviewOutboxRepository
    from app.repositories.review_session_repository import ReviewSessionRepository
    from app.services.completion_service import CompletionService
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
    # Answer every non-TEXT question (not just the required ones) so the
    # questionnaire alone carries enough grounding content — this is the
    # scenario Step 3 being optional is meant to support.
    answers = [
        AnswerInput(question_id=uuid.UUID(qq["id"]), option_ids=[uuid.UUID(qq["options"][0]["id"])])
        for qq in summary["questions"]
        if qq["kind"] != "TEXT"
    ]
    await q.submit_answers(
        campaign.public_token, session_token=session.session_token, answers=answers
    )
    await q.complete(campaign.public_token, session_token=session.session_token)

    completion = CompletionService(
        settings=get_settings(),
        session=db_session,
        campaign_repo=CampaignRepository(db_session),
        location_repo=LocationRepository(db_session),
        business_repo=BusinessRepository(db_session),
        session_repo=ReviewSessionRepository(db_session),
        outbox_repo=ReviewOutboxRepository(db_session),
        session_q_repo=SessionQuestionnaireRepository(db_session),
        catalog_repo=CatalogRepository(db_session),
        private_feedback_repo=PrivateFeedbackRepository(db_session),
        review_collection_repo=ReviewCollectionRepository(db_session),
    )
    await completion.submit_words(campaign.public_token, session_token=session.session_token, text="")
    await db_session.refresh(session)

    collection = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert collection.customer_words is None

    # `NaturalLanguageGenerator`, not `RecordingGenerator`: a real LLM writes
    # fluent prose (naming the business/location, using connective words),
    # not a verbatim echo of the input tokens. Only a generator like this
    # actually exercises the anti-hallucination overlap check the way
    # production traffic does — an echo-only fake would trivially pass
    # regardless of whether the corpus is complete.
    gen = NaturalLanguageGenerator()
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert outcome.status == "ready"
    inp = gen.last_input
    assert inp.customer_words is None
    assert inp.qa, "questionnaire answers alone must still ground the review"


@pytest.mark.parametrize("words", ["Great haircut", "Loved it"])
async def test_generation_succeeds_with_short_customer_words(db_session, words):
    """A few words — not a full sentence — must be enough. This is the
    exact shape Step 3 is now designed for."""
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id], words=words
    )
    collection = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert collection.customer_words == words

    gen = NaturalLanguageGenerator()
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert outcome.status == "ready"
    assert gen.last_input.customer_words == words


async def test_business_context_precedence_super_admin_wins(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    ctx = BusinessContextRepository(db_session)
    await ctx.add_active_version(
        business_id=biz.id, source=ContextSource.BUSINESS_OWNER,
        created_by_user_id=biz.user_id, created_by_admin_id=None,
        content={"brand_tone": "owner-tone", "emphasize": ["owner-thing"]},
    )
    await ctx.add_active_version(
        business_id=biz.id, source=ContextSource.SUPER_ADMIN,
        created_by_user_id=None, created_by_admin_id="admin-1",
        content={"brand_tone": "admin-tone"},  # emphasize left empty -> owner survives
    )
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    gen = RecordingGenerator()
    await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert gen.last_input.brand_tone == "admin-tone"  # super-admin wins
    assert gen.last_input.emphasize == ["owner-thing"]  # empty never overrides


async def test_business_description_flows_to_input_as_style_not_a_fact(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    biz.description = "Skyra offers premium hair coloring, styling, and spa treatments."
    await db_session.flush()

    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id], words="Great haircut"
    )
    gen = NaturalLanguageGenerator()
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert outcome.status == "ready"
    assert gen.last_input.business_description == biz.description
    # Generation succeeded without the model needing to mention the
    # description at all — NaturalLanguageGenerator never references it,
    # proving business_description is optional flavor, not a requirement.


async def test_redacted_snapshot_has_no_verbatim_customer_text(db_session):
    _, _, campaign, services = await _seed(db_session)
    marker = "supercalifragilisticmarkerphrase"
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id],
        words=f"My honest experience {marker} was lovely and calm.",
    )
    await make_service(db_session, generator=RecordingGenerator()).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    row = await GeneratedReviewRepository(db_session).get_current(session.id)
    import json

    dumped = json.dumps(row.input_snapshot)
    assert marker not in dumped
    assert "customer_words_char_count" in row.input_snapshot
    assert all("answer_text" not in q for q in row.input_snapshot["qa"])


# ----------------------------------------------------------------------
# Failure handling — never corrupts REVIEW_COLLECTED
# ----------------------------------------------------------------------
async def _generate_expecting_failure(db_session, campaign, session, generator, *, settings=None):
    svc = make_service(db_session, generator=generator, settings=settings)
    with pytest.raises(ExternalServiceException):
        await svc.generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )


async def test_provider_timeout_records_failed_row(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    fast = get_settings().model_copy(
        update={"review_ai_timeout_seconds": 0.2, "review_generation_session_rate_limit": 100}
    )
    await _generate_expecting_failure(
        db_session, campaign, session, TimeoutGenerator(delay=5), settings=fast
    )
    rows = await _rows(db_session, session.id)
    assert len(rows) == 1
    assert rows[0].status is GeneratedReviewStatus.FAILED
    assert rows[0].error_kind == "TIMEOUT"
    assert rows[0].is_current is False
    assert rows[0].generated_text is None
    await db_session.refresh(session)
    assert session.state is SessionState.REVIEW_COLLECTED


async def test_provider_error_records_failed_row(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(
        db_session, campaign, session, RaisingGenerator(RuntimeError("boom"))
    )
    rows = await _rows(db_session, session.id)
    assert len(rows) == 1 and rows[0].error_kind == "PROVIDER_ERROR"


async def test_malformed_output_records_failed_row(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(db_session, campaign, session, MalformedGenerator())
    rows = await _rows(db_session, session.id)
    assert len(rows) == 1 and rows[0].error_kind == "MALFORMED_OUTPUT"


async def test_empty_output_records_failed_row(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(db_session, campaign, session, MalformedGenerator())
    # empty text via EmptyTextGenerator -> MALFORMED_OUTPUT (no usable text)
    fresh = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(db_session, campaign, fresh, EmptyTextGenerator())
    rows = await _rows(db_session, fresh.id)
    assert len(rows) == 1 and rows[0].error_kind == "MALFORMED_OUTPUT"


async def test_ungrounded_output_fails_plausibility_check(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(db_session, campaign, session, UngroundedGenerator())
    rows = await _rows(db_session, session.id)
    assert len(rows) == 1 and rows[0].error_kind == "OUTPUT_VALIDATION"


async def test_provider_unconfigured_persists_nothing(db_session):
    from app.services.ai.factory import _UnconfiguredReviewGenerator

    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=_UnconfiguredReviewGenerator("nope"))
    with pytest.raises(ExternalServiceException):
        await svc.generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    assert await _rows(db_session, session.id) == []


async def test_failed_attempt_emits_content_free_event(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(
        db_session, campaign, session, RaisingGenerator(RuntimeError("boom"))
    )
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_generation_failed"]
    assert len(events) == 1
    p = events[0].payload
    assert p["error_kind"] == "PROVIDER_ERROR" and p["attempt"] == 1
    assert "generated_text" not in p and "text" not in p


# ----------------------------------------------------------------------
# Success events + logging
# ----------------------------------------------------------------------
async def test_success_emits_one_content_free_event(db_session):
    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await make_service(db_session, generator=RecordingGenerator()).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_generated"]
    assert len(events) == 1
    p = events[0].payload
    assert p["attempt"] == 1 and p["provider"] == "fake"
    assert p["generated_text_length"] > 0
    assert "generated_text" not in p


# ----------------------------------------------------------------------
# Idempotency + regeneration + history
# ----------------------------------------------------------------------
async def test_generate_is_idempotent_without_regenerate(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    gen = RecordingGenerator()
    svc = make_service(db_session, generator=gen)
    first = await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    again = await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    assert gen.calls == 1
    assert again.already_generated is True
    assert again.row.id == first.row.id
    assert len(await _rows(db_session, session.id)) == 1
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_generated"]
    assert len(events) == 1


async def test_regenerate_creates_new_row_and_moves_current(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    gen = RecordingGenerator()
    svc = make_service(db_session, generator=gen)
    first = await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    second = await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=True)
    assert gen.calls == 2
    assert second.row.id != first.row.id
    assert second.row.attempt == 2
    rows = await _rows(db_session, session.id)
    assert len(rows) == 2
    assert [r.is_current for r in rows] == [False, True]
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_generated"]
    assert len(events) == 2
    assert {e.payload["attempt"] for e in events} == {1, 2}


async def test_regeneration_preserves_prior_edit(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    await svc.save_edit(campaign.public_token, session_token=session.session_token,
                        text="My carefully edited version of the review.")
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=True)
    rows = await _rows(db_session, session.id)
    assert rows[0].edited_text == "My carefully edited version of the review."
    assert rows[1].edited_text is None
    assert rows[1].is_current is True


# ----------------------------------------------------------------------
# Editing — three-field separation
# ----------------------------------------------------------------------
async def test_edit_stored_separately_from_generated_and_customer_words(db_session):
    _, _, campaign, services = await _seed(db_session)
    words = "Genuinely the calmest salon visit I have had, and the cut suits me."
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id], words=words
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    gen_outcome = await svc.generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    generated = gen_outcome.row.generated_text
    edited = "A shorter, punchier take that I prefer."
    out = await svc.save_edit(
        campaign.public_token, session_token=session.session_token, text=f"  {edited}  "
    )
    row = out.row
    from app.repositories.review_collection_repository import ReviewCollectionRepository

    collection = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    assert collection.customer_words == words  # RC-3 source untouched
    assert row.generated_text == generated  # AI text untouched
    assert row.edited_text == edited  # stripped, stored separately
    assert row.edited_text_char_count == len(edited)
    assert generated != edited != words


async def test_edit_before_generation_is_conflict(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    with pytest.raises(ConflictException):
        await make_service(db_session, generator=RecordingGenerator()).save_edit(
            campaign.public_token, session_token=session.session_token, text="hi"
        )


@pytest.mark.parametrize("bad", ["", "   ", "\n\t "])
async def test_edit_empty_is_422(db_session, bad):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    with pytest.raises(ValidationException):
        await svc.save_edit(campaign.public_token, session_token=session.session_token, text=bad)


async def test_edit_over_limit_is_422(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    limit = get_settings().review_edit_max_length
    with pytest.raises(ValidationException):
        await svc.save_edit(
            campaign.public_token, session_token=session.session_token, text="x" * (limit + 1)
        )


async def test_first_edit_emits_event_resave_does_not(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    await svc.save_edit(campaign.public_token, session_token=session.session_token, text="first edit here")
    await svc.save_edit(campaign.public_token, session_token=session.session_token, text="second edit text")
    events = [r for r in await _outbox(db_session, campaign.id)
              if r.event_name == "review.review_edited"]
    assert len(events) == 1
    assert "edited_text" not in events[0].payload and "text" not in events[0].payload


# ----------------------------------------------------------------------
# Caps
# ----------------------------------------------------------------------
async def test_success_cap_blocks_further_generation(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    tight = get_settings().model_copy(
        update={
            "review_ai_max_generations_per_session": 1,
            "review_generation_session_rate_limit": 100,
        }
    )
    gen = RecordingGenerator()
    svc = make_service(db_session, generator=gen, settings=tight)
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    with pytest.raises(RateLimitException):
        await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=True)
    assert gen.calls == 1


async def test_transient_failures_do_not_consume_success_cap(db_session):
    """3 timeouts still leave the 3-success allowance intact — a 4th attempt
    is permitted (until the broader attempt ceiling)."""
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    fast = get_settings().model_copy(
        update={
            "review_ai_timeout_seconds": 0.2,
            "review_ai_max_attempts_per_session": 10,
            "review_generation_session_rate_limit": 100,
        }
    )
    for _ in range(3):
        await _generate_expecting_failure(
            db_session, campaign, session, TimeoutGenerator(delay=5), settings=fast
        )
    # successes still 0 -> a real attempt is allowed and succeeds
    outcome = await make_service(db_session, generator=RecordingGenerator(), settings=fast).generate(
        campaign.public_token, session_token=session.session_token, regenerate=True
    )
    assert outcome.status == "ready"
    rows = await _rows(db_session, session.id)
    assert [r.status for r in rows] == [
        GeneratedReviewStatus.FAILED,
        GeneratedReviewStatus.FAILED,
        GeneratedReviewStatus.FAILED,
        GeneratedReviewStatus.SUCCEEDED,
    ]
    assert rows[-1].attempt == 4


async def test_attempt_ceiling_blocks_even_transient_retries(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    fast = get_settings().model_copy(
        update={
            "review_ai_timeout_seconds": 0.2,
            "review_ai_max_attempts_per_session": 2,
            "review_generation_session_rate_limit": 100,
        }
    )
    for _ in range(2):
        await _generate_expecting_failure(
            db_session, campaign, session, TimeoutGenerator(delay=5), settings=fast
        )
    with pytest.raises(RateLimitException):
        await make_service(db_session, generator=RecordingGenerator(), settings=fast).generate(
            campaign.public_token, session_token=session.session_token, regenerate=True
        )


# ----------------------------------------------------------------------
# Concurrency lock
# ----------------------------------------------------------------------
async def test_lock_held_returns_conflict(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    lock_key = f"review-gen:{session.id}"
    await redis_client.acquire_idempotency_lock(lock_key, ttl_seconds=30)
    try:
        with pytest.raises(ConflictException):
            await make_service(db_session, generator=RecordingGenerator()).generate(
                campaign.public_token, session_token=session.session_token, regenerate=False
            )
        assert await _rows(db_session, session.id) == []
    finally:
        await redis_client.release_idempotency_lock(lock_key)


async def test_degraded_mode_still_generates_when_lock_backend_errors(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )

    class _BrokenRedis:
        async def acquire_idempotency_lock(self, *a, **k):
            raise RuntimeError("redis down")

        async def release_idempotency_lock(self, *a, **k):
            raise RuntimeError("redis down")

        async def is_rate_limited(self, *a, **k):
            raise RuntimeError("redis down")

    outcome = await make_service(
        db_session, generator=RecordingGenerator(), redis=_BrokenRedis()
    ).generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    assert outcome.status == "ready"
    row = await GeneratedReviewRepository(db_session).get_current(session.id)
    assert row is not None and row.is_current is True


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_two_concurrent_generations_with_no_lock_cannot_both_succeed():
    """PH-1-C: even with the Redis mutex completely unavailable for BOTH
    racers (the RC-10 'expired / degraded lock' case), the DB uniqueness
    constraints — `uq(session_id, attempt)` + partial-unique `is_current` —
    guarantee at most one successful current review; the other request
    resolves as a `ConflictException`.

    Genuine concurrency on two real `database.session_scope()` connections.
    An `asyncio.Barrier` inside the injected generator pins BOTH requests
    inside the critical section at once (each has already computed
    `attempt = next_attempt()` and re-checked `get_current()`), so they
    genuinely collide on the `INSERT` — not two effectively-sequential calls.
    """
    from app.db.session import database
    from app.services.ai.input import ReviewGenerationResult

    class _BrokenRedis:
        async def acquire_idempotency_lock(self, *a, **k):
            raise RuntimeError("redis down")

        async def release_idempotency_lock(self, *a, **k):
            raise RuntimeError("redis down")

        async def is_rate_limited(self, *a, **k):
            raise RuntimeError("redis down")

    barrier = asyncio.Barrier(2)

    class _BarrierGenerator:
        async def generate(self, inputs):
            await barrier.wait()  # both racers are now past next_attempt + re-check
            bits = [inputs.customer_words or ""] + [a.answer_text for a in inputs.qa]
            text = " ".join(b for b in bits if b) or "A good visit overall, thank you."
            return ReviewGenerationResult(
                text=text[: inputs.max_chars], provider="fake", model="fake-1",
                prompt_tokens=1, completion_tokens=1,
            )

    async def impl():
        async with database.session_scope() as seed:
            _, _, campaign, services = await _seed(seed)
            session = await drive_to_review_collected(
                seed, campaign, service_ids=[services["haircut"].id]
            )
            token, session_token, session_id = (
                campaign.public_token,
                session.session_token,
                session.id,
            )

        async def _gen():
            async with database.session_scope() as s:
                return await make_service(
                    s, generator=_BarrierGenerator(), redis=_BrokenRedis()
                ).generate(token, session_token=session_token, regenerate=False)

        results = await asyncio.gather(_gen(), _gen(), return_exceptions=True)

        async with database.session_scope() as check:
            rows = list(
                await check.scalars(
                    select(GeneratedReview).where(GeneratedReview.session_id == session_id)
                )
            )
        await database.dispose()
        return results, rows

    results, rows = asyncio.run(impl())

    successes = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConflictException)]
    other = [
        r for r in results
        if isinstance(r, Exception) and not isinstance(r, ConflictException)
    ]
    assert other == [], f"unexpected error(s): {other!r}"
    assert len(successes) == 1, f"expected exactly one winner, got {results!r}"
    assert len(conflicts) == 1
    assert successes[0].status == "ready"

    succeeded = [r for r in rows if r.status is GeneratedReviewStatus.SUCCEEDED]
    current = [r for r in rows if r.is_current]
    assert len(succeeded) == 1  # the loser's INSERT never committed
    assert len(current) == 1
    assert current[0].id == succeeded[0].id


async def test_db_partial_unique_is_the_current_pointer_backstop(db_session):
    """Two rows can never both be is_current for a session."""
    from sqlalchemy.exc import IntegrityError

    biz, loc, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    repo = GeneratedReviewRepository(db_session)
    common = dict(
        session_id=session.id, review_collection_id=uuid.uuid4(),
        campaign_id=campaign.id, location_id=loc.id, business_id=biz.id, rating=5,
        status=GeneratedReviewStatus.SUCCEEDED, is_current=True,
        generated_text="a", generated_text_char_count=1,
        question_set_version_ids=[], service_ids=[],
    )
    # review_collection_id FK must be real
    from app.repositories.review_collection_repository import ReviewCollectionRepository

    rc = await ReviewCollectionRepository(db_session).get_by_session_id(session.id)
    common["review_collection_id"] = rc.id
    await repo.create(attempt=1, **common)
    with pytest.raises(IntegrityError):
        await repo.create(attempt=2, **common)


# ----------------------------------------------------------------------
# get_current
# ----------------------------------------------------------------------
async def test_get_current_states(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    svc = make_service(db_session, generator=RecordingGenerator())
    assert (await svc.get_current(campaign.public_token, session_token=session.session_token)).status == "none"
    await svc.generate(campaign.public_token, session_token=session.session_token, regenerate=False)
    assert (await svc.get_current(campaign.public_token, session_token=session.session_token)).status == "ready"


async def test_get_current_reports_failed_when_only_failures(db_session):
    _, _, campaign, services = await _seed(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[services["haircut"].id]
    )
    await _generate_expecting_failure(
        db_session, campaign, session, RaisingGenerator(RuntimeError("boom"))
    )
    out = await make_service(db_session, generator=RecordingGenerator()).get_current(
        campaign.public_token, session_token=session.session_token
    )
    assert out.status == "failed"
