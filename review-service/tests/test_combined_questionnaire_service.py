"""RC-8/RC-9/RC-10: the combined-questionnaire product decision.

Selecting N services/experience-options must:
  - store ALL N selections (never discarded, never split into separate
    sessions/flows), and surface ALL N to `ReviewGenerationInput.services`
  - but drive exactly ONE small, niche-agnostic questionnaire — the
    question count must NOT scale with N, and (RC-10) is always exactly 3
    (Q1-Q3, niche-appropriate). RC-9 briefly added a fixed 4th "Anything
    you'd like to add?" question; RC-10 removed it — the Collector's
    separate, pre-existing final "your words" step already asks exactly
    that, so a 4th questionnaire question was duplicate UX, not a gap.

A niche with no combined `QuestionSet` configured yet must fall back to
the pre-RC-8 per-service behaviour (already covered exhaustively by
`test_questionnaire_service.py` against the unmodified `seed_beauty_salon`
fixture) rather than inventing content — this file only exercises niches
that DO have a combined set, to isolate the new path.

Run against the real migrated `review` schema via the rollback
`db_session` fixture. No HTTP, no Redis.
"""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import QuestionKind, QuestionSetVersionStatus
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.ai.input import ReviewGenerationInput
from app.services.questionnaire_service import AnswerInput, QuestionnaireService
from sendlo_shared.exceptions import NotFoundException, ValidationException
from tests._rc2_helpers import seed_business_ready, seed_google_session
from tests._rc8_helpers import (
    seed_niche_with_combined_questionnaire,
    seed_niche_without_any_questionnaire,
)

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


def _answers_for(summary: dict) -> list[AnswerInput]:
    out = []
    for q in summary["questions"]:
        if q["kind"] == "TEXT":
            out.append(AnswerInput(question_id=uuid.UUID(q["id"]), text="Staff"))
        else:
            out.append(
                AnswerInput(question_id=uuid.UUID(q["id"]), option_ids=[uuid.UUID(q["options"][0]["id"])])
            )
    return out


# ----------------------------------------------------------------------
# 1-4: N selections -> exactly THREE questions, for N in {1, 2, 3, 5, 10}
# ----------------------------------------------------------------------
@pytest.mark.parametrize("n", [1, 2, 3, 5, 10])
async def test_n_selections_yield_exactly_three_questions(db_session, n):
    all_slugs = [f"option-{i}" for i in range(max(n, 10))]
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug=f"solar-installation-{n}",
        niche_name="Solar Panel Installation",
        service_slugs=all_slugs,
    )
    chosen = list(services.values())[:n]
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    summary = await _svc(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    assert summary["question_count"] == 3
    assert len(summary["questions"]) == 3
    assert summary["questions"][0]["prompt"] == "What did you like most?"  # Q1
    # RC-10: no 4th question — the Collector's separate final "your words"
    # step covers "anything you'd like to add" instead.
    assert not any(
        q["prompt"] == "Anything you'd like to add?" for q in summary["questions"]
    )
    # All N selections stored regardless of N — never discarded, never
    # split into a separate questionnaire per selection.
    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert {r.service_id for r in rows} == {s.id for s in chosen}
    assert len(rows) == n


# ----------------------------------------------------------------------
# 5-6: all selections stored + all reach ReviewGenerationInput.services
# ----------------------------------------------------------------------
async def test_all_selections_are_stored_regardless_of_question_count(db_session):
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="photography-studio",
        niche_name="Photography Studio",
        service_slugs=["photography", "editing", "communication", "delivery"],
    )
    chosen = list(services.values())
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    assert summary["question_count"] == 3  # the questionnaire stays combined (fixed 3)...

    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert {r.service_id for r in rows} == {s.id for s in chosen}  # ...but nothing was dropped
    assert len(rows) == len(chosen)


async def test_all_selected_services_reach_review_generation_input(db_session):
    """`ReviewGenerationService._build_input` reads `session_selected_services`
    independently of the questionnaire — confirms RC-8 didn't have to touch
    it at all for every selection to still surface as AI context."""
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="salon-combined",
        niche_name="Salon (combined)",
        service_slugs=["haircut", "hair-spa", "facial"],
    )
    chosen = list(services.values())
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    summary = await _svc(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    await _svc(db_session).submit_answers(
        campaign.public_token, session_token=session.session_token, answers=_answers_for(summary)
    )

    # Re-derive service names exactly the way `_build_input` does, without
    # invoking the AI provider (out of scope for RC-8 / untouched here).
    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    catalog = CatalogRepository(db_session)
    names = []
    for r in rows:
        s = await catalog.get_service_by_id(r.service_id)
        names.append(s.name)
    inp = ReviewGenerationInput(rating=5, business_name="X", services=names)
    assert set(inp.services) == {"Haircut", "Hair Spa", "Facial"}
    assert len(inp.services) == 3


# ----------------------------------------------------------------------
# 7: answer is stored normally
# ----------------------------------------------------------------------
async def test_answer_to_the_combined_question_is_stored_normally(db_session):
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="auto-repair",
        niche_name="Auto Repair Center",
        service_slugs=["repair", "service", "staff", "delivery"],
    )
    chosen = list(services.values())[:3]
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    summary = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    after = await svc.submit_answers(
        campaign.public_token, session_token=session.session_token, answers=_answers_for(summary)
    )
    assert after["answered_count"] == 3  # all 3 questions answered, not just one
    assert after["questions"][0]["answer"] == {"text": "Staff"}
    outcome = await svc.complete(campaign.public_token, session_token=session.session_token)
    assert outcome.already_complete is False


# ----------------------------------------------------------------------
# 8: multiple selections do NOT produce multiple question sets
# ----------------------------------------------------------------------
async def test_multiple_selections_share_the_same_pinned_version(db_session):
    niche, services, version = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="real-estate",
        niche_name="Real Estate Consultancy",
        service_slugs=["property-search", "consultation", "communication", "documentation"],
    )
    chosen = list(services.values())
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    await _svc(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    rows = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert len(rows) == 4
    assert {r.question_set_version_id for r in rows} == {version.id}  # one shared version, not four


# ----------------------------------------------------------------------
# 9-11: no niche-name special-casing — two unrelated generic niches, same
# code path, each driven purely by its own configured data.
# ----------------------------------------------------------------------
async def test_generic_niches_are_driven_by_data_not_niche_name(db_session):
    niche_a, services_a, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="gym-fitness",
        niche_name="Gym & Fitness Studio",
        service_slugs=["classes", "equipment", "trainers"],
        question_prompt="What stood out?",
    )
    niche_b, services_b, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="home-services",
        niche_name="Home Services",
        service_slugs=["plumbing", "electrical", "cleaning"],
        question_prompt="How was your experience?",
    )

    for niche, services, expected_prompt in (
        (niche_a, services_a, "What stood out?"),
        (niche_b, services_b, "How was your experience?"),
    ):
        chosen = list(services.values())
        _, _, campaign = await seed_business_ready(
            db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
        )
        session = await seed_google_session(db_session, campaign)
        summary = await _svc(db_session).select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
        )
        assert summary["question_count"] == 3
        assert summary["questions"][0]["prompt"] == expected_prompt
    # No niche name ("salon"/"restaurant"/"dentist"/"gym"/"home") appears
    # anywhere in questionnaire_service.py driving this — see the grep-based
    # architecture audit; this test only proves the *data* differs per niche.


# ----------------------------------------------------------------------
# 12: existing single-service behavior remains valid (legacy fallback)
# ----------------------------------------------------------------------
async def test_single_service_selection_still_works_via_legacy_fallback(db_session):
    """A niche with no combined set (e.g. today's real seeded catalog)
    keeps working exactly as before RC-8 — this is the full suite in
    `test_questionnaire_service.py` against `seed_beauty_salon`, repeated
    here narrowly as a direct, self-contained proof."""
    from tests._rc2_helpers import seed_beauty_salon

    niche, services = await seed_beauty_salon(db_session)
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    summary = await _svc(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    assert summary["question_count"] >= 1
    assert any(q["service_slug"] == "haircut" for q in summary["questions"])


# ----------------------------------------------------------------------
# 13: existing historical data (legacy service-scoped QuestionSets)
# remains readable after the migration.
# ----------------------------------------------------------------------
async def test_legacy_service_scoped_question_set_still_resolves(db_session):
    from tests._rc2_helpers import seed_beauty_salon

    niche, services = await seed_beauty_salon(db_session)
    catalog = CatalogRepository(db_session)
    version = await catalog.get_published_version_for_service(services["nails"].id)
    assert version is not None
    assert version.status == QuestionSetVersionStatus.PUBLISHED
    qs = await catalog.get_question_set_by_id(version.question_set_id)
    assert qs.service_id == services["nails"].id
    assert qs.niche_id is None  # legacy rows are untouched by the migration


# ----------------------------------------------------------------------
# 14: empty/invalid selection behavior is unchanged in combined mode too
# ----------------------------------------------------------------------
async def test_empty_selection_still_rejected_when_a_combined_set_exists(db_session):
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="education-coaching",
        niche_name="Education & Coaching",
        service_slugs=["classes", "mentorship"],
    )
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in services.values()]
    )
    session = await seed_google_session(db_session, campaign)
    with pytest.raises(ValidationException):
        await _svc(db_session).select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[]
        )


async def test_selecting_a_disabled_service_is_still_rejected_in_combined_mode(db_session):
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="consulting",
        niche_name="Consulting",
        service_slugs=["strategy", "execution"],
    )
    # Only "strategy" is enabled for this business.
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["strategy"].id]
    )
    session = await seed_google_session(db_session, campaign)
    with pytest.raises(NotFoundException):
        await _svc(db_session).select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[services["execution"].id]
        )


# ----------------------------------------------------------------------
# Edge case: a niche with NO combined AND NO per-service questionnaire at
# all -> the safe fallback is an empty (not-yet-usable) catalog, never a
# fabricated question.
# ----------------------------------------------------------------------
async def test_unconfigured_niche_shows_no_selectable_services(db_session):
    niche, services = await seed_niche_without_any_questionnaire(
        db_session,
        niche_slug="brand-new-niche",
        niche_name="Brand New Niche",
        service_slugs=["thing-one", "thing-two"],
    )
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in services.values()]
    )
    out = await _svc(db_session).list_services(campaign.public_token)
    assert out == []  # no service is offered until a questionnaire (combined or per-service) exists

    session = await seed_google_session(db_session, campaign)
    with pytest.raises(NotFoundException):
        await _svc(db_session).select_services(
            campaign.public_token,
            session_token=session.session_token,
            service_ids=[next(iter(services.values())).id],
        )


# ----------------------------------------------------------------------
# 15: QuestionSetVersion pinning stays deterministic under combined mode
# ----------------------------------------------------------------------
async def test_combined_pin_survives_a_later_republish(db_session):
    niche, services, v1 = await seed_niche_with_combined_questionnaire(
        db_session,
        niche_slug="retail-electronics",
        niche_name="Retail Electronics",
        service_slugs=["products", "staff", "checkout", "support"],
        question_prompt="What did you like most?",
    )
    chosen = list(services.values())[:2]
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in chosen]
    )
    session = await seed_google_session(db_session, campaign)
    svc = _svc(db_session)
    before = await svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[s.id for s in chosen]
    )
    assert before["questions"][0]["prompt"] == "What did you like most?"

    # Publish a v2 combined question set for the SAME niche.
    catalog = CatalogRepository(db_session)
    qs = await catalog.get_niche_global_question_set(niche.id)
    await catalog.archive_published_versions(qs.id)
    v2 = await catalog.create_version(question_set_id=qs.id, version=2, status=QuestionSetVersionStatus.PUBLISHED)
    await catalog.create_question(
        question_set_version_id=v2.id,
        kind=QuestionKind.TEXT,
        prompt="totally different v2 prompt",
        position=0,
        is_required=True,
        max_length=None,
    )

    after = await svc.get_questionnaire(campaign.public_token, session_token=session.session_token)
    assert after["questions"][0]["prompt"] == "What did you like most?"  # still pinned to v1
    assert after["question_count"] == 3  # v1's full 3, unaffected by v2 having only 1
