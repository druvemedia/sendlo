"""Service-layer tests for `QuestionnaireDraftService` (RC-2 AI).

Covers: draft generation (DRAFT status, AI metadata, live PUBLISHED
untouched), the data-driven-not-branched proof, per-business publish +
resolution precedence, ownership/scope isolation, admin global path,
discard, and every failure mode (malformed output, provider error,
timeout) leaving nothing persisted. Version pinning is re-checked.
"""

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.enums import QuestionKind, QuestionSetGeneratedBy, QuestionSetVersionStatus
from app.models.question_set import QuestionSetVersion
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.questionnaire_generation_attempt_repository import (
    QuestionnaireGenerationAttemptRepository,
)
from app.repositories.review_outbox_repository import ReviewOutboxRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.services.ai.providers.template_generator import TemplateQuestionnaireGenerator
from app.services.ai.questionnaire_input import (
    GeneratedOption,
    GeneratedQuestion,
    QuestionnaireGenerationResult,
)
from app.services.business_context_service import BusinessContextService
from app.services.business_service import BusinessService
from app.services.questionnaire_draft_service import QuestionnaireDraftService
from app.services.questionnaire_service import QuestionnaireService
from sendlo_shared.exceptions import (
    ConflictException,
    ExternalServiceException,
    NotFoundException,
    ValidationException,
)
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session

pytestmark = pytest.mark.asyncio


class _FakeGenerator:
    def __init__(self, *, result=None, exc=None, delay=0.0):
        self._result = result
        self._exc = exc
        self._delay = delay
        self.calls = 0

    async def generate(self, inputs):
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._exc is not None:
            raise self._exc
        return self._result


def _good_result() -> QuestionnaireGenerationResult:
    return QuestionnaireGenerationResult(
        questions=[
            GeneratedQuestion(
                kind="SINGLE_SELECT",
                prompt="Rate it",
                required=True,
                options=[GeneratedOption("a", "A"), GeneratedOption("b", "B")],
            ),
            GeneratedQuestion(kind="TEXT", prompt="More?", required=False, max_length=500),
        ],
        provider="fake",
        model="fake-1",
        prompt_tokens=11,
        completion_tokens=22,
    )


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
    ).create(user_id=user_id, name="Skyra", description="A calm neighbourhood salon", niche_id=niche_id)


async def _all_qsv(db):
    return list(await db.scalars(select(QuestionSetVersion)))


async def _attempts(db, *, status=None):
    from app.models.questionnaire_generation_attempt import QuestionnaireGenerationAttempt

    stmt = select(QuestionnaireGenerationAttempt)
    if status is not None:
        stmt = stmt.where(QuestionnaireGenerationAttempt.status == status)
    return list(await db.scalars(stmt))


# ----------------------------------------------------------------------
async def test_owner_generate_creates_draft_with_ai_metadata_global_untouched(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    catalog = CatalogRepository(db_session)
    global_pub_before = await catalog.get_published_version_for_service(services["haircut"].id)

    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    version = await svc.generate_owner_draft(
        user_id=user_id,
        business_id=business.id,
        service_id=services["haircut"].id,
        objective="capture the styling experience",
    )

    assert version.status is QuestionSetVersionStatus.DRAFT
    assert version.generated_by is QuestionSetGeneratedBy.AI
    assert version.generation_provider == "fake"
    assert version.generation_model == "fake-1"
    assert version.generation_input_hash and len(version.generation_input_hash) == 64
    assert version.generation_input_snapshot["service_slug"] == "haircut"
    assert version.generated_by_user_id == user_id
    assert version.generated_by_admin_id is None
    assert version.source_version_id == global_pub_before.id

    # The live global version for this service is unchanged.
    global_pub_after = await catalog.get_published_version_for_service(services["haircut"].id)
    assert global_pub_after.id == global_pub_before.id
    assert global_pub_after.status is QuestionSetVersionStatus.PUBLISHED


async def test_generated_drafts_differ_by_service_with_no_branching(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    business = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session)  # the real TemplateQuestionnaireGenerator

    prompts = {}
    for slug in ("haircut", "hair-colour", "nails"):
        version = await svc.generate_owner_draft(
            user_id=user_id, business_id=business.id, service_id=services[slug].id, objective=None
        )
        qs = await CatalogRepository(db_session).list_questions_for_versions([version.id])
        prompts[slug] = [q.prompt for q in qs]

    assert prompts["haircut"] != prompts["hair-colour"] != prompts["nails"]
    assert any("Haircut" in p for p in prompts["haircut"])
    assert any("Hair Colour" in p for p in prompts["hair-colour"])
    assert any("Nails" in p for p in prompts["nails"])


async def test_publish_owner_draft_is_business_scoped_and_wins_resolution(db_session):
    owner = uuid.uuid4()
    other_owner = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=owner, niche_id=niche.id)
    other_biz = await _business_with_niche(db_session, user_id=other_owner, niche_id=niche.id)
    catalog = CatalogRepository(db_session)
    global_v = await catalog.get_published_version_for_service(services["haircut"].id)

    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await svc.generate_owner_draft(
        user_id=owner, business_id=biz.id, service_id=services["haircut"].id, objective=None
    )
    result = await svc.publish_owner_draft(
        user_id=owner, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
    )
    assert result["status"] == "PUBLISHED"
    assert result["previous_version_id"] is None  # no prior business version

    # This business now resolves to its own override; the other business
    # still gets the global template.
    biz_v = await catalog.get_published_version_for_service(
        services["haircut"].id, business_id=biz.id
    )
    other_v = await catalog.get_published_version_for_service(
        services["haircut"].id, business_id=other_biz.id
    )
    assert biz_v.id == draft.id
    assert other_v.id == global_v.id


async def test_owner_cannot_reach_another_businesss_or_global_draft(db_session):
    owner = uuid.uuid4()
    intruder = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=owner, niche_id=niche.id)
    intruder_biz = await _business_with_niche(db_session, user_id=intruder, niche_id=niche.id)
    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await svc.generate_owner_draft(
        user_id=owner, business_id=biz.id, service_id=services["haircut"].id, objective=None
    )

    with pytest.raises(NotFoundException):
        await svc.get_owner_draft(
            user_id=intruder,
            business_id=intruder_biz.id,
            service_id=services["haircut"].id,
            version_id=draft.id,
        )
    with pytest.raises(NotFoundException):
        await svc.publish_owner_draft(
            user_id=intruder,
            business_id=intruder_biz.id,
            service_id=services["haircut"].id,
            version_id=draft.id,
        )
    # And the global published version is not reachable via the owner path.
    catalog = CatalogRepository(db_session)
    global_v = await catalog.get_published_version_for_service(services["haircut"].id)
    with pytest.raises(NotFoundException):
        await svc.publish_owner_draft(
            user_id=owner, business_id=biz.id, service_id=services["haircut"].id, version_id=global_v.id
        )


async def test_admin_generate_and_publish_global(db_session):
    niche, services = await seed_beauty_salon(db_session)
    catalog = CatalogRepository(db_session)
    v_before = await catalog.get_published_version_for_service(services["nails"].id)

    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await svc.generate_admin_draft(
        admin_id="admin-3",
        service_id=services["nails"].id,
        context={"brand_tone": "precise", "emphasize": ["shape", "colour"]},
        objective="nail experience",
    )
    assert draft.generated_by is QuestionSetGeneratedBy.AI
    assert draft.generated_by_admin_id == "admin-3"
    assert draft.generated_by_user_id is None

    result = await svc.publish_admin_draft(
        admin_id="admin-3", service_id=services["nails"].id, version_id=draft.id
    )
    assert result["previous_version_id"] == str(v_before.id)
    v_after = await catalog.get_published_version_for_service(services["nails"].id)
    assert v_after.id == draft.id
    assert (await catalog.get_version_by_id(v_before.id)).status is QuestionSetVersionStatus.ARCHIVED


async def test_discard_draft(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await svc.generate_owner_draft(
        user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
    )
    out = await svc.discard_owner_draft(
        user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
    )
    assert out["status"] == "ARCHIVED"
    assert (await CatalogRepository(db_session).get_version_by_id(draft.id)).status is (
        QuestionSetVersionStatus.ARCHIVED
    )
    with pytest.raises(ConflictException):
        await svc.publish_owner_draft(
            user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
        )


@pytest.mark.parametrize(
    "bad",
    [
        # unknown kind
        [GeneratedQuestion(kind="MYSTERY", prompt="x", options=[])],
        # select with no options
        [GeneratedQuestion(kind="SINGLE_SELECT", prompt="x", options=[])],
        # duplicate option value
        [
            GeneratedQuestion(
                kind="SINGLE_SELECT",
                prompt="x",
                options=[GeneratedOption("same", "A"), GeneratedOption("same", "B")],
            )
        ],
        # empty prompt
        [GeneratedQuestion(kind="TEXT", prompt="   ")],
        # too many questions
        [GeneratedQuestion(kind="TEXT", prompt=f"q{i}") for i in range(200)],
    ],
)
async def test_malformed_ai_output_no_draft_version_but_records_failed_attempt(db_session, bad):
    """AI-1: malformed provider output is a generation FAILURE (502), not a
    client 422, and it is now RECORDED as a FAILED
    questionnaire_generation_attempts row — no DRAFT version is created."""
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    result = QuestionnaireGenerationResult(questions=bad, provider="fake", model="m")
    svc = _draft_service(db_session, generator=_FakeGenerator(result=result))
    before = len(await _all_qsv(db_session))
    with pytest.raises(ExternalServiceException):
        await svc.generate_owner_draft(
            user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
        )
    assert len(await _all_qsv(db_session)) == before
    failed = await _attempts(db_session, status="FAILED")
    assert len(failed) == 1
    assert failed[0].error_kind == "VALIDATION_ERROR"
    assert failed[0].question_set_version_id is None
    assert failed[0].business_id == biz.id


async def test_provider_failure_no_draft_version_but_records_failed_attempt(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session, generator=_FakeGenerator(exc=RuntimeError("boom")))
    before = len(await _all_qsv(db_session))
    with pytest.raises(ExternalServiceException):
        await svc.generate_owner_draft(
            user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
        )
    assert len(await _all_qsv(db_session)) == before
    failed = await _attempts(db_session, status="FAILED")
    assert len(failed) == 1 and failed[0].error_kind == "UNKNOWN"


async def test_generation_timeout_no_draft_version_but_records_failed_attempt(db_session):
    import asyncio as _asyncio

    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(
        db_session, generator=_FakeGenerator(exc=_asyncio.TimeoutError())
    )
    before = len(await _all_qsv(db_session))
    with pytest.raises(ExternalServiceException):
        await svc.generate_owner_draft(
            user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
        )
    assert len(await _all_qsv(db_session)) == before
    failed = await _attempts(db_session, status="FAILED")
    assert len(failed) == 1 and failed[0].error_kind == "TIMEOUT"


async def test_publish_twice_is_conflict(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await svc.generate_owner_draft(
        user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
    )
    await svc.publish_owner_draft(
        user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
    )
    with pytest.raises(ConflictException):
        await svc.publish_owner_draft(
            user_id=user_id, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
        )


async def test_effective_context_merges_super_admin_over_owner(db_session):
    user_id = uuid.uuid4()
    niche, _ = await seed_beauty_salon(db_session)
    biz = await _business_with_niche(db_session, user_id=user_id, niche_id=niche.id)
    ctx = BusinessContextService(
        business_repo=BusinessRepository(db_session),
        context_repo=BusinessContextRepository(db_session),
    )
    await ctx.create_owner_version(
        user_id=user_id, business_id=biz.id, content={"brand_tone": "owner-tone", "emphasize": ["speed"]}
    )
    await ctx.upsert_admin_version(
        business_id=biz.id, admin_id="a1", content={"brand_tone": "admin-tone"}
    )
    merged = await BusinessContextRepository(db_session).get_effective_context(biz.id)
    assert merged["brand_tone"] == "admin-tone"  # super-admin wins
    assert merged["emphasize"] == ["speed"]  # owner-only key survives


async def test_version_pinning_survives_publishing_a_new_business_draft(db_session):
    """A session pinned to the global version keeps it even after the
    business publishes its own AI override mid-session."""
    niche, services = await seed_beauty_salon(db_session)
    biz, loc, campaign = await seed_business_ready(
        db_session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
    )
    session = await seed_google_session(db_session, campaign)
    q_svc = QuestionnaireService(
        settings=get_settings(),
        campaign_repo=CampaignRepository(db_session),
        location_repo=LocationRepository(db_session),
        business_repo=BusinessRepository(db_session),
        session_repo=ReviewSessionRepository(db_session),
        outbox_repo=ReviewOutboxRepository(db_session),
        catalog_repo=CatalogRepository(db_session),
        offering_repo=BusinessServiceRepository(db_session),
        session_q_repo=SessionQuestionnaireRepository(db_session),
    )
    summary_before = await q_svc.select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[services["haircut"].id]
    )
    pinned = sorted(q["prompt"] for q in summary_before["questions"])

    d_svc = _draft_service(db_session, generator=_FakeGenerator(result=_good_result()))
    draft = await d_svc.generate_owner_draft(
        user_id=biz.user_id, business_id=biz.id, service_id=services["haircut"].id, objective=None
    )
    await d_svc.publish_owner_draft(
        user_id=biz.user_id, business_id=biz.id, service_id=services["haircut"].id, version_id=draft.id
    )

    summary_after = await q_svc.get_questionnaire(
        campaign.public_token, session_token=session.session_token
    )
    assert sorted(q["prompt"] for q in summary_after["questions"]) == pinned
