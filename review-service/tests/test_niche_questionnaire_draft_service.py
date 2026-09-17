"""RC-8: Super Admin + Business Console support for the niche-level
COMBINED questionnaire, built on the same `QuestionnaireDraftService`
engine as RC-2's per-service drafts — no separate AI generation engine,
no new admin system.

Covers: admin generates/publishes/discards a niche's global combined
draft; an owner generates/publishes a business-scoped override of it
(the "how does business-level override coexist with niche-level combined"
answer — same opt-in shape as the existing per-service override); the
resulting `QuestionSet` always has `niche_id` set and `service_id` NULL;
generation always requests `max_questions=1` for a niche scope (using the
real, non-mocked `TemplateQuestionnaireGenerator`, not a fake); and scope
isolation (a niche draft can't be fetched through the service-scoped
methods or another niche's/business's scope).
"""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.questionnaire_generation_attempt_repository import (
    QuestionnaireGenerationAttemptRepository,
)
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator
from app.services.business_service import BusinessService
from app.services.catalog_service import CatalogService
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from sendlo_shared.exceptions import ConflictException, NotFoundException
from tests._rc2_helpers import seed_beauty_salon
from tests._rc8_helpers import seed_niche_with_combined_questionnaire

pytestmark = pytest.mark.asyncio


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
# Admin: generate / publish / discard a niche's global combined draft
# ----------------------------------------------------------------------
async def test_admin_generate_creates_a_niche_scoped_question_set(db_session):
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
    assert qs.business_id is None  # the global template, not an override

    questions = await catalog.list_questions_for_versions([version.id])
    assert len(questions) == 1  # _NICHE_MAX_QUESTIONS=1, honoured by the real generator
    assert "Solar Panel Installation" in questions[0].prompt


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
# Owner: business-scoped OVERRIDE of the niche's combined questionnaire —
# the "coexistence" answer for section 7 of the product spec.
# ----------------------------------------------------------------------
async def test_owner_generate_creates_a_business_override_not_the_niche_global(db_session):
    user_id = uuid.uuid4()
    niche, services, admin_version = await seed_niche_with_combined_questionnaire(
        db_session, niche_slug="gym-fitness", niche_name="Gym & Fitness Studio",
        service_slugs=["classes", "equipment", "trainers"],
    )
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)

    svc = _draft_service(db_session)
    version = await svc.generate_owner_niche_draft(
        user_id=user_id, business_id=business.id, objective="warm and encouraging tone"
    )
    catalog = CatalogRepository(db_session)
    qs = await catalog.get_question_set_by_id(version.question_set_id)
    assert qs.niche_id == niche.id
    assert qs.business_id == business.id  # an override, not the global set
    assert qs.id != admin_version.question_set_id

    # The niche's own global combined version is untouched.
    global_qs = await catalog.get_niche_global_question_set(niche.id)
    assert global_qs.id == admin_version.question_set_id
    live_global = await catalog.get_published_version(global_qs.id)
    assert live_global.id == admin_version.id


async def test_owner_publish_override_wins_over_niche_global(db_session):
    user_id = uuid.uuid4()
    niche, services, admin_version = await seed_niche_with_combined_questionnaire(
        db_session, niche_slug="education-coaching", niche_name="Education & Coaching",
        service_slugs=["classes", "mentorship"], question_prompt="What did you like most?",
    )
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session)
    version = await svc.generate_owner_niche_draft(user_id=user_id, business_id=business.id, objective=None)
    await svc.publish_owner_niche_draft(user_id=user_id, business_id=business.id, version_id=version.id)

    catalog = CatalogRepository(db_session)
    # Business override resolves ahead of the niche global for this business...
    resolved = await catalog.get_published_version_for_niche(niche.id, business_id=business.id)
    assert resolved.id == version.id
    # ...but a DIFFERENT business under the same niche still gets the global.
    other_business = await _business_with_niche(db_session, user_id=uuid.uuid4(), niche_id=niche.id)
    resolved_other = await catalog.get_published_version_for_niche(niche.id, business_id=other_business.id)
    assert resolved_other.id == admin_version.id


async def test_owner_niche_published_reports_override_vs_global_honestly(db_session):
    user_id = uuid.uuid4()
    niche, services, admin_version = await seed_niche_with_combined_questionnaire(
        db_session, niche_slug="consulting", niche_name="Consulting", service_slugs=["strategy", "execution"],
    )
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session)

    # Before any override: falls back to the niche global, honestly reported.
    result = await svc.get_owner_niche_published(user_id=user_id, business_id=business.id)
    assert result is not None
    _, _, is_override = result
    assert is_override is False

    version = await svc.generate_owner_niche_draft(user_id=user_id, business_id=business.id, objective=None)
    await svc.publish_owner_niche_draft(user_id=user_id, business_id=business.id, version_id=version.id)

    result = await svc.get_owner_niche_published(user_id=user_id, business_id=business.id)
    _, _, is_override = result
    assert is_override is True


async def test_owner_niche_published_is_none_when_niche_has_no_combined_set(db_session):
    """The legacy-fallback niche (beauty-salon has no niche-level set) —
    this is exactly the signal a future Business Console UI would use to
    know the business is on the per-service fallback."""
    user_id = uuid.uuid4()
    niche, _services = await seed_beauty_salon(db_session)
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session)
    result = await svc.get_owner_niche_published(user_id=user_id, business_id=business.id)
    assert result is None


async def test_owner_cannot_generate_before_a_niche_is_set(db_session):
    user_id = uuid.uuid4()
    business = await BusinessService(
        business_repo=BusinessRepository(db_session), catalog_repo=CatalogRepository(db_session)
    ).create(user_id=user_id, name="No Niche Yet")
    svc = _draft_service(db_session)
    with pytest.raises(ConflictException):
        await svc.generate_owner_niche_draft(user_id=user_id, business_id=business.id, objective=None)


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
    niche_b = await _fresh_niche(db_session, slug="hotel-hospitality", name="Hotel", service_slugs=["room", "dining"])
    svc = _draft_service(db_session)
    version_a = await svc.generate_admin_niche_draft(admin_id="a1", niche_id=niche_a.id, context={}, objective=None)
    with pytest.raises(NotFoundException):
        await svc.get_admin_niche_draft(admin_id="a1", niche_id=niche_b.id, version_id=version_a.id)
