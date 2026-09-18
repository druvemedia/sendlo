"""RC-9/RC-10: Super Admin is the SOLE authority for a niche's combined
questionnaire, built on the same `QuestionnaireDraftService` engine as
RC-2's per-service drafts — no separate AI generation engine, no new admin
system. There is no business-owner override of a niche's combined
questionnaire anymore (RC-8 briefly added one; RC-9 removed it as a
product decision — see the module docstring in
`questionnaire_draft_service.py`).

RC-10: the combined questionnaire is exactly 3 questions (Q1-Q3), not 4.
RC-9 briefly added a fixed 4th "Anything you'd like to add?" question;
removed — the Collector's existing separate final "your words" step
already asks exactly that, so a 4th questionnaire question was pure
duplicate UX.

Covers: admin generates/publishes/discards a niche's global combined
draft, always ending up with exactly 3 questions with locked semantic
roles (main offering / staff / overall); the resulting `QuestionSet`
always has `niche_id` set and `service_id`/`business_id` NULL; count
enforcement at both generate-time and publish-time; and scope isolation
(a niche draft can't be fetched through the service-scoped methods or
another niche's scope).
"""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import QuestionKind, QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.questionnaire_generation_attempt_repository import (
    QuestionnaireGenerationAttemptRepository,
)
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationResult,
)
from app.services.business_service import BusinessService
from app.services.questionnaire_draft_service import (
    _COMBINED_TOTAL_QUESTIONS,
    QuestionnaireDraftService,
)
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc8_helpers import seed_niche_with_combined_questionnaire

pytestmark = pytest.mark.asyncio


class _FixedGenerator:
    """A fake `QuestionnaireGenerator` returning exactly the questions
    given — used to prove the exact-count enforcement independently of the
    real `TemplateQuestionnaireGenerator`'s own behaviour."""

    def __init__(self, questions: list[GeneratedQuestion]) -> None:
        self._questions = questions

    async def generate(self, inputs) -> QuestionnaireGenerationResult:
        return QuestionnaireGenerationResult(
            questions=self._questions, provider="fixed", model="fixed-1"
        )


def _text_q(prompt: str) -> GeneratedQuestion:
    return GeneratedQuestion(kind="TEXT", prompt=prompt, required=True, max_length=None)


def _draft_service(db, *, generator=None):
    return QuestionnaireDraftService(
        settings=get_settings(),
        session=db,
        business_repo=BusinessRepository(db),
        catalog_repo=CatalogRepository(db),
        context_repo=BusinessContextRepository(db),
        outbox_repo=ReviewOutboxRepository(db),
        attempt_repo=QuestionnaireGenerationAttemptRepository(db),
        generator=generator or TemplateQuestionnaireGenerator(),
    )


async def _business_with_niche(db, *, user_id, niche_id):
    return await BusinessService(
        business_repo=BusinessRepository(db), catalog_repo=CatalogRepository(db)
    ).create(user_id=user_id, name="Sunrise Solar", niche_id=niche_id)


async def _fresh_niche(db, *, slug, name, service_slugs):
    repo = CatalogRepository(db)
    niche = await repo.create_niche(slug=slug, name=name)
    for i, s in enumerate(service_slugs):
        await repo.create_service(niche_id=niche.id, slug=s, name=s.title(), description=None, position=i)
    return niche


# ----------------------------------------------------------------------
# Admin: generate / publish / discard a niche's global combined draft —
# always exactly 3 questions (RC-10), never a 4th.
# ----------------------------------------------------------------------
async def test_admin_generate_creates_a_niche_scoped_question_set_with_three_questions(db_session):
    niche = await _fresh_niche(
        db_session, slug="solar-installation", name="Solar Panel Installation",
        service_slugs=["installation", "consultation", "support", "product"],
    )
    svc = _draft_service(db_session)  # real TemplateQuestionnaireGenerator, no mocking
    version = await svc.generate_admin_niche_draft(
        admin_id="admin-1", niche_id=niche.id, context={}, objective=None
    )

    assert version.status is QuestionSetVersionStatus.DRAFT
    assert version.generated_by is QuestionSetGeneratedBy.AI

    catalog = CatalogRepository(db_session)
    qs = await catalog.get_question_set_by_id(version.question_set_id)
    assert qs.niche_id == niche.id
    assert qs.service_id is None  # RC-8 scope constraint: niche XOR service
    assert qs.business_id is None  # RC-9: niches have no business override at all

    questions = await catalog.list_questions_for_versions([version.id])
    assert len(questions) == _COMBINED_TOTAL_QUESTIONS == 3

    # Q1-Q3: niche-appropriate (the real template generator interpolates
    # the niche's own name — data, not a hardcoded branch), generated,
    # non-empty. Exact semantic-role wording is covered in detail by
    # `test_niche_questionnaire_has_correct_semantic_roles` below.
    for q in questions:
        assert q.prompt.strip()

    # RC-10: no 4th "Anything you'd like to add?" question — the
    # Collector's separate final "your words" step covers that instead.
    assert not any("anything you'd like to add" in q.prompt.lower() for q in questions)


# ----------------------------------------------------------------------
# The fixed SEMANTIC roles (main offering / staff / overall) must hold for
# every niche — proven with the REAL, non-mocked
# `TemplateQuestionnaireGenerator` across four unrelated niches, including
# one nobody could have hardcoded (Solar Panel Installation).
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "niche_name,niche_slug",
    [
        ("Beauty Salon", "semantic-salon"),
        ("Restaurant", "semantic-restaurant"),
        ("Gym & Fitness Studio", "semantic-gym"),
        ("Solar Panel Installation", "semantic-solar"),
    ],
)
async def test_niche_questionnaire_has_correct_semantic_roles(db_session, niche_name, niche_slug):
    niche = await _fresh_niche(db_session, slug=niche_slug, name=niche_name, service_slugs=["a", "b", "c"])
    svc = _draft_service(db_session)  # real TemplateQuestionnaireGenerator, no mocking
    version = await svc.generate_admin_niche_draft(
        admin_id="admin-1", niche_id=niche.id, context={}, objective=None
    )
    questions = await CatalogRepository(db_session).list_questions_for_versions([version.id])
    assert len(questions) == 3

    q1, q2, q3 = questions

    # Q1 — main service/product/treatment/experience: mentions what was
    # experienced AND this niche by name, so it reads correctly whether
    # the customer selected one or several of this niche's options.
    assert "like most" in q1.prompt.lower()
    assert niche_name in q1.prompt
    assert q1.kind is QuestionKind.MULTI_SELECT
    assert q1.is_required is True

    # Q2 — staff/team/service delivery: fully generic, no niche name at
    # all, since "staff or team" already reads correctly everywhere —
    # this is the strongest proof of no niche-specific branching: it is
    # BYTE-IDENTICAL across all four completely different niches.
    assert q2.prompt == "How was your experience with our staff or team?"
    assert niche_name not in q2.prompt
    assert q2.kind is QuestionKind.SINGLE_SELECT
    assert q2.is_required is True

    # Q3 — overall experience: mentions this niche by name.
    assert "overall experience" in q3.prompt.lower()
    assert niche_name in q3.prompt
    assert q3.kind is QuestionKind.SINGLE_SELECT
    assert q3.is_required is True

    # RC-10: no 4th question of any kind, fixed or otherwise.
    for q in questions:
        assert q.prompt != "Anything you'd like to add?"


async def test_semantic_q2_is_identical_across_niches_proving_no_niche_branch(db_session):
    """The same assertion as above, made explicit: if Q2 were the product
    of an `if niche == ...` branch, at least one of these four wildly
    different niches would differ. None do."""
    svc = _draft_service(db_session)
    prompts = set()
    for i, (name, slug) in enumerate(
        [
            ("Beauty Salon", "q2-salon"),
            ("Restaurant", "q2-restaurant"),
            ("Gym & Fitness Studio", "q2-gym"),
            ("Solar Panel Installation", "q2-solar"),
        ]
    ):
        niche = await _fresh_niche(db_session, slug=slug, name=name, service_slugs=[f"svc{i}"])
        version = await svc.generate_admin_niche_draft(
            admin_id="admin-1", niche_id=niche.id, context={}, objective=None
        )
        questions = await CatalogRepository(db_session).list_questions_for_versions([version.id])
        assert len(questions) == 3
        prompts.add(questions[1].prompt)
    assert prompts == {"How was your experience with our staff or team?"}


async def test_admin_publish_makes_it_the_niche_global_combined_version(db_session):
    niche = await _fresh_niche(
        db_session, slug="photography-studio", name="Photography Studio",
        service_slugs=["photography", "editing", "communication", "delivery"],
    )
    svc = _draft_service(db_session)
    version = await svc.generate_admin_niche_draft(
        admin_id="admin-1", niche_id=niche.id, context={}, objective=None
    )
    result = await svc.publish_admin_niche_draft(admin_id="admin-1", niche_id=niche.id, version_id=version.id)
    assert result["status"] == "PUBLISHED"

    live = await CatalogRepository(db_session).get_published_version_for_niche(niche.id)
    assert live is not None
    assert live.id == version.id
    questions = await CatalogRepository(db_session).list_questions_for_versions([live.id])
    assert len(questions) == 3


async def test_admin_republish_archives_the_previous_combined_version(db_session):
    niche = await _fresh_niche(
        db_session, slug="auto-repair", name="Auto Repair Center",
        service_slugs=["repair", "service", "staff", "delivery"],
    )
    svc = _draft_service(db_session)
    v1 = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective=None)
    await svc.publish_admin_niche_draft(admin_id="a1", niche_id=niche.id, version_id=v1.id)

    v2 = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective="v2")
    await svc.publish_admin_niche_draft(admin_id="a1", niche_id=niche.id, version_id=v2.id)

    catalog = CatalogRepository(db_session)
    v1_fresh = await catalog.get_version_by_id(v1.id)
    assert v1_fresh.status is QuestionSetVersionStatus.ARCHIVED
    live = await catalog.get_published_version_for_niche(niche.id)
    assert live.id == v2.id


async def test_admin_can_discard_a_niche_draft_without_publishing(db_session):
    niche = await _fresh_niche(
        db_session, slug="real-estate", name="Real Estate Consultancy",
        service_slugs=["property-search", "consultation"],
    )
    svc = _draft_service(db_session)
    version = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective=None)
    result = await svc.discard_admin_niche_draft(admin_id="a1", niche_id=niche.id, version_id=version.id)
    assert result["status"] == "ARCHIVED"
    assert await CatalogRepository(db_session).get_published_version_for_niche(niche.id) is None


async def test_admin_list_niche_drafts(db_session):
    niche = await _fresh_niche(
        db_session, slug="home-services", name="Home Services", service_slugs=["plumbing", "electrical"]
    )
    svc = _draft_service(db_session)
    v1 = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective=None)
    v2 = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective="try again")
    drafts = await svc.list_admin_niche_drafts(admin_id="a1", niche_id=niche.id)
    assert {d.id for d in drafts} == {v1.id, v2.id}
    assert all(d.status is QuestionSetVersionStatus.DRAFT for d in drafts)


async def test_generating_for_an_unknown_niche_is_rejected(db_session):
    svc = _draft_service(db_session)
    with pytest.raises(NotFoundException):
        await svc.generate_admin_niche_draft(
            admin_id="a1", niche_id=uuid.uuid4(), context={}, objective=None
        )


# ----------------------------------------------------------------------
# Question-count enforcement — generate time
# ----------------------------------------------------------------------
async def test_generate_rejects_a_generator_that_under_produces(db_session):
    """The generator is asked for exactly 3; if it returns fewer, that
    must be rejected, not silently persisted short."""
    niche = await _fresh_niche(
        db_session, slug="under-produce", name="Under Produce Co", service_slugs=["a", "b"]
    )
    svc = _draft_service(db_session, generator=_FixedGenerator([_text_q("Only one question")]))
    with pytest.raises(ExternalServiceException):
        await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective=None)

    # Nothing was persisted — no draft left behind by a rejected generation.
    drafts = await svc.list_admin_niche_drafts(admin_id="a1", niche_id=niche.id)
    assert drafts == []


async def test_generate_rejects_a_generator_that_over_produces(db_session):
    """Even though only 3 were requested, a misbehaving generator (or a
    future real provider not honouring `max_questions`) returning too many
    must be rejected by the upper-bound check, not truncated."""
    niche = await _fresh_niche(
        db_session, slug="over-produce", name="Over Produce Co", service_slugs=["a", "b"]
    )
    over = [_text_q(f"Extra question {i}") for i in range(5)]
    svc = _draft_service(db_session, generator=_FixedGenerator(over))
    with pytest.raises(ExternalServiceException):
        await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche.id, context={}, objective=None)


# ----------------------------------------------------------------------
# Question-count enforcement — publish time (defense in depth)
# ----------------------------------------------------------------------
async def test_publish_rejects_a_niche_draft_that_does_not_have_exactly_three_questions(db_session):
    """A malformed niche-scoped draft — however it got created — must
    never be publishable. Constructed directly via the repository to
    simulate a row that bypassed `_generate`'s own enforcement (e.g. an
    old row, or a future alternate creation path)."""
    niche = await _fresh_niche(
        db_session, slug="malformed-niche", name="Malformed Niche", service_slugs=["a"]
    )
    catalog = CatalogRepository(db_session)
    qs = await catalog.create_question_set(niche_id=niche.id, name="Malformed", business_id=None)
    version = await catalog.create_version(
        question_set_id=qs.id, version=1, status=QuestionSetVersionStatus.DRAFT
    )
    await catalog.create_question(
        question_set_version_id=version.id, kind=QuestionKind.TEXT,
        prompt="Only one question", position=0, is_required=True, max_length=None,
    )

    svc = _draft_service(db_session)
    with pytest.raises(ValidationException):
        await svc.publish_admin_niche_draft(admin_id="a1", niche_id=niche.id, version_id=version.id)

    # Still a draft — the invalid publish attempt changed nothing.
    fresh = await catalog.get_version_by_id(version.id)
    assert fresh.status is QuestionSetVersionStatus.DRAFT


async def test_publish_rejects_a_niche_draft_with_four_questions_too(db_session):
    """RC-10 regression guard: a draft that has the OLD (RC-9) 4-question
    shape — e.g. a row left over from before this change, or a future
    generator that reintroduces a 4th question — must also be rejected,
    not accepted because 4 used to be valid."""
    niche = await _fresh_niche(
        db_session, slug="four-question-niche", name="Four Question Niche", service_slugs=["a"]
    )
    catalog = CatalogRepository(db_session)
    qs = await catalog.create_question_set(niche_id=niche.id, name="Four", business_id=None)
    version = await catalog.create_version(
        question_set_id=qs.id, version=1, status=QuestionSetVersionStatus.DRAFT
    )
    for i, prompt in enumerate(["Q1", "Q2", "Q3", "Anything you'd like to add?"]):
        await catalog.create_question(
            question_set_version_id=version.id, kind=QuestionKind.TEXT,
            prompt=prompt, position=i, is_required=False, max_length=None,
        )

    svc = _draft_service(db_session)
    with pytest.raises(ValidationException):
        await svc.publish_admin_niche_draft(admin_id="a1", niche_id=niche.id, version_id=version.id)


# ----------------------------------------------------------------------
# Business owner needs no action — the published niche questionnaire
# applies automatically, with no per-business override to configure.
# ----------------------------------------------------------------------
async def test_business_owner_does_not_need_to_generate_or_publish_anything(db_session):
    niche, services, _ = await seed_niche_with_combined_questionnaire(
        db_session, niche_slug="gym-fitness", niche_name="Gym & Fitness Studio",
        service_slugs=["classes", "equipment", "trainers"],
    )
    # The owner does nothing beyond picking the niche (`_business_with_niche`
    # is exactly "select niche" — no questionnaire call of any kind).
    business = await _business_with_niche(db_session, user_id=uuid.uuid4(), niche_id=niche.id)

    resolved = await CatalogRepository(db_session).get_published_version_for_niche(niche.id)
    assert resolved is not None
    questions = await CatalogRepository(db_session).list_questions_for_versions([resolved.id])
    assert len(questions) == 3
    # Confirms this is really the SAME niche-global version an actual
    # customer session under this business would be pinned to.
    _, _, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[s.id for s in services.values()]
    )
    assert campaign.location_id is not None  # sanity: seeding succeeded
    assert business.niche_id == niche.id


async def test_published_niche_questionnaire_serves_multiple_businesses_identically(db_session):
    """No owner action, no per-business override possible anymore — every
    business under the niche resolves the exact same version."""
    niche, services, admin_version = await seed_niche_with_combined_questionnaire(
        db_session, niche_slug="hotel-hospitality", niche_name="Hotel", service_slugs=["room", "spa"],
    )
    biz_a = await _business_with_niche(db_session, user_id=uuid.uuid4(), niche_id=niche.id)
    biz_b = await _business_with_niche(db_session, user_id=uuid.uuid4(), niche_id=niche.id)
    assert biz_a.id != biz_b.id

    catalog = CatalogRepository(db_session)
    resolved = await catalog.get_published_version_for_niche(niche.id)
    assert resolved.id == admin_version.id  # both businesses would resolve this exact version


# ----------------------------------------------------------------------
# Scope isolation
# ----------------------------------------------------------------------
async def test_niche_draft_is_not_visible_through_the_service_scoped_getter(db_session):
    """A niche-scoped draft and a service-scoped draft must never be
    cross-addressable, even by coincidence of id — proves
    `_scoped_qs_or_404` actually discriminates on scope, not just on
    `business_id`."""
    niche, services = await seed_beauty_salon(db_session)
    admin_svc = _draft_service(db_session)
    niche_version = await admin_svc.generate_admin_niche_draft(
        admin_id="a1", niche_id=niche.id, context={}, objective=None
    )
    with pytest.raises(NotFoundException):
        await admin_svc.get_admin_draft(
            admin_id="a1", service_id=services["haircut"].id, version_id=niche_version.id
        )


async def test_one_niches_draft_is_not_visible_through_another_niches_scope(db_session):
    niche_a = await _fresh_niche(db_session, slug="retail-electronics", name="Retail Electronics", service_slugs=["products"])
    niche_b = await _fresh_niche(db_session, slug="hotel-hospitality-2", name="Hotel", service_slugs=["room", "dining"])
    svc = _draft_service(db_session)
    version_a = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche_a.id, context={}, objective=None)
    with pytest.raises(NotFoundException):
        await svc.get_admin_niche_draft(admin_id="a1", niche_id=niche_b.id, version_id=version_a.id)
