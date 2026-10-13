"""RC-FIX-1/RC-FIX-2: generation with many selected services, end to end
through the real `RouterReviewGenerator` + `ProviderRouter` (fake provider
adapter — no AI call) and the real migrated `review` schema (rollback
`db_session`).

The niche gets a published COMBINED questionnaire, as in production: every
selected service pins the same version, so many services means many service
NAMES but still only one short answer — the shape that failed in production.
"""

import copy
import json
import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.enums import GeneratedReviewStatus, QuestionKind, QuestionSetVersionStatus
from app.models.generated_review import GeneratedReview
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.session_questionnaire_repository import SessionQuestionnaireRepository
from app.scripts.seed_questionnaire import BEAUTY_SALON
from app.services import review_generation_service as gen_module
from app.services.ai.router_generators import RouterReviewGenerator
from app.services.catalog_service import CatalogService
from sendlo_ai import AdapterResult, ProviderPlan, ProviderRouter
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from tests._rc2_helpers import seed_business_ready
from tests._rc3_helpers import _questionnaire_service, seed_google_session
from tests._rc4_helpers import drive_to_review_collected, make_service

pytestmark = pytest.mark.asyncio

_NAMES = [
    "Haircut", "Hair Spa", "Beard Trim", "Head Massage", "Hair Colour", "Facial", "Manicure",
    "Pedicure", "Waxing", "Threading", "Keratin Smoothing", "Scalp Treatment", "Blow Dry",
    "Bridal Makeup", "Nail Art", "Eyebrow Shaping", "Hair Straightening", "Deep Conditioning",
    "Party Makeup", "Body Polishing", "Head Wash",
]
_NATURAL_REVIEW = (
    "I had a wonderful visit at Skyra in Vashi. The haircut and hair spa were done with real care, "
    "and the staff made me feel comfortable throughout. Everything felt relaxed and unhurried, and "
    "I left feeling refreshed. I would happily recommend it to friends."
)
_THIN_WORDS = "Loved it"


class _Adapter:
    """A fake provider: returns `text` from `complete()`, counts calls."""

    name = "OPENAI"

    def __init__(self, text: str) -> None:
        self._text = text
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        return AdapterResult(text=self._text, parsed=None, model=model, prompt_tokens=900,
                             completion_tokens=90, finish_reason="stop", request_id="r1")


def _generator(text: str) -> tuple[RouterReviewGenerator, _Adapter]:
    adapter = _Adapter(text)
    router = ProviderRouter(plans=[ProviderPlan(adapter=adapter, model="gpt-4o-mini")],
                            per_provider_seconds=15.0, chain_seconds=45.0)
    s = get_settings()
    return RouterReviewGenerator(router=router, min_overlap_ratio=s.review_ai_min_input_overlap_ratio,
                                 max_output_tokens=s.review_ai_max_output_tokens), adapter


async def _seed_many_services(db, *, enabled: int = 21, inactive_last: bool = False):
    """A niche with 21 services (cloned from the beauty-salon seed under new slugs) and a
    published combined questionnaire of one required single-select question."""
    template = BEAUTY_SALON["services"][0]
    suffix = uuid.uuid4().hex[:8]
    services = []
    for i, name in enumerate(_NAMES, start=1):
        svc = copy.deepcopy(template)
        svc.update(slug=f"multi-{suffix}-{i}", name=name, position=i)
        svc["question_set"]["name"] = f"{name} questionnaire"
        services.append(svc)
    niche_slug = f"multi-salon-{suffix}"
    await CatalogService(catalog_repo=CatalogRepository(db)).upsert_catalog(
        niche={"slug": niche_slug, "name": "Multi Salon"}, services=services
    )
    repo = CatalogRepository(db)
    niche = await repo.get_niche_by_slug(niche_slug)
    rows = [await repo.get_service_by_slug(niche_id=niche.id, slug=s["slug"]) for s in services]

    qs = await repo.create_question_set(niche_id=niche.id, name="Combined visit questions")
    version = await repo.create_version(question_set_id=qs.id, version=1, status=QuestionSetVersionStatus.PUBLISHED)
    q = await repo.create_question(question_set_version_id=version.id, kind=QuestionKind.SINGLE_SELECT,
                                   prompt="How was your visit?", position=1, is_required=True, max_length=None)
    await repo.create_option(question_id=q.id, value="very_good", label="Very good", position=1)
    if inactive_last:
        rows[-1].is_active = False
        await db.flush()

    _, _, campaign = await seed_business_ready(db, niche_id=niche.id, enabled_service_ids=[r.id for r in rows[:enabled]])
    return campaign, rows


async def _rows(db, session_id):
    return list(await db.scalars(
        select(GeneratedReview).where(GeneratedReview.session_id == session_id).order_by(GeneratedReview.attempt)
    ))


def _capture_failure_logs(monkeypatch) -> list[dict]:
    logged: list[dict] = []

    def _warning(event, *args, extra=None, **kwargs):
        if event == "review_generation.failed":
            logged.append(dict(extra or {}))

    monkeypatch.setattr(gen_module.logger, "warning", _warning)
    return logged


# ----------------------------------------------------------------------
# 7. Ten services, thin input, normal review → succeeds
# ----------------------------------------------------------------------
async def test_ten_services_with_thin_input_and_a_normal_review_succeed(db_session):
    campaign, rows = await _seed_many_services(db_session)
    selected = [r.id for r in rows[:10]]
    session = await drive_to_review_collected(db_session, campaign, service_ids=selected, words=_THIN_WORDS)

    gen, adapter = _generator(_NATURAL_REVIEW)
    outcome = await make_service(db_session, generator=gen).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )

    assert outcome.status == "ready" and adapter.calls == 1
    (row,) = await _rows(db_session, session.id)
    assert row.status == GeneratedReviewStatus.SUCCEEDED
    assert row.generated_text == _NATURAL_REVIEW
    assert sorted(row.service_ids) == sorted(selected)
    assert len(row.input_snapshot["services"]) == 10


# ----------------------------------------------------------------------
# 8 + 12. A validation rejection: 502 retryable, one FAILED row, session unchanged,
# a safe structured reason in the log, and the next attempt numbered correctly
# ----------------------------------------------------------------------
async def test_a_validation_rejection_is_a_retryable_502_with_a_safe_reason_and_retry_works(db_session, monkeypatch):
    logged = _capture_failure_logs(monkeypatch)
    campaign, rows = await _seed_many_services(db_session)
    session = await drive_to_review_collected(
        db_session, campaign, service_ids=[r.id for r in rows[:10]], words=_THIN_WORDS
    )
    state_before = session.state

    bad_text = "Great place."  # too_short
    gen, _ = _generator(bad_text)
    with pytest.raises(ExternalServiceException) as exc:
        await make_service(db_session, generator=gen).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    assert exc.value.status_code == 502
    assert exc.value.errors == [{"retryable": True}]

    (failed,) = await _rows(db_session, session.id)
    assert (failed.status, failed.attempt, failed.error_kind) == (GeneratedReviewStatus.FAILED, 1, "VALIDATION_ERROR")
    await db_session.refresh(session)
    assert session.state == state_before

    (event,) = logged
    assert event["rejection_reason"] == "too_short"
    assert event["error_kind"] == "VALIDATION_ERROR"
    assert bad_text not in json.dumps(event)

    good, _ = _generator(_NATURAL_REVIEW)
    outcome = await make_service(db_session, generator=good).generate(
        campaign.public_token, session_token=session.session_token, regenerate=False
    )
    assert outcome.status == "ready"
    attempts = [(r.attempt, r.status) for r in await _rows(db_session, session.id)]
    assert attempts == [(1, GeneratedReviewStatus.FAILED), (2, GeneratedReviewStatus.SUCCEEDED)]


async def test_low_overlap_rejection_logs_its_reason_and_never_the_text(db_session, monkeypatch):
    logged = _capture_failure_logs(monkeypatch)
    campaign, rows = await _seed_many_services(db_session)
    words = (
        "Priya listened carefully, explained every step of the treatment, kept checking the "
        "temperature, and finished with a relaxing scalp massage before styling."
    )
    session = await drive_to_review_collected(db_session, campaign, service_ids=[r.id for r in rows[:10]], words=words)
    ungrounded = (
        "Absolutely phenomenal establishment whose peerless artisans delivered transcendent luxury "
        "beyond every conceivable expectation imaginable for discerning patrons everywhere."
    )
    gen, _ = _generator(ungrounded)
    with pytest.raises(ExternalServiceException):
        await make_service(db_session, generator=gen).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    (event,) = logged
    assert event["rejection_reason"] == "low_input_overlap"
    dumped = json.dumps(event)
    assert "phenomenal" not in dumped and "Priya" not in dumped


async def test_a_non_validation_failure_logs_no_rejection_reason(db_session, monkeypatch):
    logged = _capture_failure_logs(monkeypatch)
    campaign, rows = await _seed_many_services(db_session)
    session = await drive_to_review_collected(db_session, campaign, service_ids=[rows[0].id], words=_THIN_WORDS)

    class _Down(_Adapter):
        async def complete(self, **_kw):
            from sendlo_ai import AIErrorKind, ProviderError

            raise ProviderError(AIErrorKind.SERVER_ERROR, provider="OPENAI", detail="HTTP 500 internal")

    router = ProviderRouter(plans=[ProviderPlan(adapter=_Down(""), model="m")], per_provider_seconds=15.0, chain_seconds=45.0)
    gen = RouterReviewGenerator(router=router, min_overlap_ratio=0.35, max_output_tokens=600)
    with pytest.raises(ExternalServiceException):
        await make_service(db_session, generator=gen).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    (event,) = logged
    assert event["error_kind"] == "SERVER_ERROR"
    assert "rejection_reason" not in event  # an adapter's detail string is never logged as a reason


def test_an_unknown_rejection_detail_is_logged_as_unavailable():
    from sendlo_ai import AIErrorKind, ProviderError

    assert gen_module._safe_rejection_reason(ProviderError(AIErrorKind.VALIDATION_ERROR, detail="low_input_overlap")) == "low_input_overlap"
    assert gen_module._safe_rejection_reason(ProviderError(AIErrorKind.VALIDATION_ERROR, detail="free text: customer said X")) == "unavailable"
    assert gen_module._safe_rejection_reason(ProviderError(AIErrorKind.MALFORMED_OUTPUT, detail="")) == "unavailable"
    assert gen_module._safe_rejection_reason(ProviderError(AIErrorKind.TIMEOUT, detail="low_input_overlap")) is None


# ----------------------------------------------------------------------
# 9-11. Selection rules are unchanged
# ----------------------------------------------------------------------
async def test_twenty_one_services_are_rejected_by_the_existing_limit(db_session):
    campaign, rows = await _seed_many_services(db_session)
    assert get_settings().max_services_per_session == 20
    session = await seed_google_session(db_session, campaign, rating=5)
    with pytest.raises(ValidationException):
        await _questionnaire_service(db_session).select_services(
            campaign.public_token, session_token=session.session_token, service_ids=[r.id for r in rows]
        )


async def test_twenty_services_are_accepted(db_session):
    campaign, rows = await _seed_many_services(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)
    await _questionnaire_service(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[r.id for r in rows[:20]]
    )
    assert len(await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)) == 20


async def test_duplicate_service_ids_are_deduplicated(db_session):
    campaign, rows = await _seed_many_services(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)
    a, b = rows[0].id, rows[1].id
    await _questionnaire_service(db_session).select_services(
        campaign.public_token, session_token=session.session_token, service_ids=[a, a, b, a]
    )
    selected = await SessionQuestionnaireRepository(db_session).list_selected_services(session.id)
    assert sorted(s.service_id for s in selected) == sorted([a, b])


async def test_disabled_and_inactive_services_keep_their_existing_not_found_behaviour(db_session):
    campaign, rows = await _seed_many_services(db_session, enabled=20, inactive_last=True)
    svc = _questionnaire_service(db_session)
    session = await seed_google_session(db_session, campaign, rating=5)
    with pytest.raises(NotFoundException):  # not enabled for this business
        await svc.select_services(campaign.public_token, session_token=session.session_token, service_ids=[rows[20].id])
    with pytest.raises(NotFoundException):  # inactive in the catalog
        await svc.select_services(campaign.public_token, session_token=session.session_token, service_ids=[rows[-1].id])
