"""Fix A: after a provider SAFETY_REFUSAL the image run makes exactly ONE more
call with the scene-only prompt (no people, bodies or skin). Production
(2026-10-18) refusals were all body-treatment topics ("Back Massage in Vashi",
"Argan oil spa in Ghansoli"). Mocked generators only — never a real provider.
"""
from __future__ import annotations

import asyncio

import pytest

from app.models.enums import GmbPostSeriesOccurrenceStatus as O
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from app.services import gmb_post_image_service as image_module
from app.services.gmb_post_image_service import GmbPostImageService
from app.services.image.image_generators import GeneratedImage
from sendlo_ai import AIErrorKind, ProviderError
from tests.image_test_utils import FakeRedis, make_image, make_store
from tests.series_test_utils import DistinctTextGenerator, graph, insert_occurrence, insert_series
from tests.test_gmb_post_auto_approval import TOMORROW, _consented_location, _reload, on
from tests.test_gmb_post_image_jobs import _generation, _image, _run_jobs, _settings
from tests.test_gmb_post_image_service import _build, _gen, _location
from tests.test_gmb_post_topic_source import _HAIR_COLORING, _skyra
from tests.test_gmb_post_image_jobs import _gen as _job_gen

pytestmark = pytest.mark.asyncio

_NO_PEOPLE = "No people of any kind"
_ORIGINAL_PEOPLE_RULE = "if people appear they must be generic and non-identifying"


def _refusal() -> ProviderError:
    return ProviderError(AIErrorKind.SAFETY_REFUSAL, provider="OPENAI", model="gpt-image-test", detail="moderation")


class ScriptedImageGenerator:
    """Plays one scripted outcome per call: an exception to raise, bytes to
    return, or an awaitable delay ("hang"). Records every prompt."""

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.prompts: list[str] = []

    @property
    def calls(self) -> int:
        return len(self.prompts)

    async def generate(self, prompt: str) -> GeneratedImage:
        self.prompts.append(prompt)
        outcome = self._outcomes.pop(0) if self._outcomes else make_image()
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "hang":
            await asyncio.sleep(30)
        data = outcome if isinstance(outcome, bytes) else make_image()
        return GeneratedImage(data=data, mime_type="image/jpeg", provider="OPENAI", model="gpt-image-test")


def _line(prompt: str, label: str) -> str | None:
    return next((line for line in prompt.splitlines() if line.startswith(f"{label}:")), None)


def _assert_text_untouched(row) -> None:
    assert getattr(row.status, "value", row.status) == "SUCCEEDED"
    assert row.body and row.workflow_status == "GENERATED"


# ---------------------------------------------------------------- inline path
async def test_a_first_success_makes_one_call_with_the_unchanged_prompt(db_session):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(make_image())
    svc, *_ = _build(db_session, image_gen=gen)

    row = await _gen(svc, owner, loc)

    assert gen.calls == 1
    assert _ORIGINAL_PEOPLE_RULE in gen.prompts[0] and _NO_PEOPLE not in gen.prompts[0]
    assert row.image_status == "SUCCEEDED"


async def test_a_refusal_then_scene_only_success_stores_the_image(db_session):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), make_image())
    svc, _img, store, fake, _ = _build(db_session, image_gen=gen)

    row = await _gen(svc, owner, loc)

    assert gen.calls == 2
    first, retry = gen.prompts
    # The retry keeps the SAME grounded service context...
    for label in ("SUBJECT", "SERVICE", "BUSINESS TYPE"):
        assert _line(retry, label) == _line(first, label)
    assert _line(first, "SUBJECT") is not None
    # ...depicts the setting with no people, bodies or skin, and keeps every no-text rule.
    assert _NO_PEOPLE in retry and "no exposed skin" in retry and "no one giving or receiving a treatment" in retry
    assert "equipment, towels and linens, products, decor, lighting and ambience" in retry
    assert _ORIGINAL_PEOPLE_RULE not in retry
    assert "The image must contain NO text of any kind" in retry and "no QR codes" in retry
    # The normal success pipeline ran: validated, composed, stored, recorded.
    assert row.image_status == "SUCCEEDED" and row.image_error_kind is None
    assert row.image_object_key == store.key_for(row.id) and row.image_object_key in fake.objects
    assert (row.image_width, row.image_content_type) == (1200, "image/jpeg")
    _assert_text_untouched(row)


async def test_two_refusals_stay_failed_safety_refusal_after_exactly_two_calls(db_session):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), _refusal())
    svc, _img, _store, fake, _ = _build(db_session, image_gen=gen)

    row = await _gen(svc, owner, loc)

    assert gen.calls == 2
    assert (row.image_status, row.image_error_kind) == ("FAILED", "SAFETY_REFUSAL")
    assert row.image_object_key is None and fake.objects == {}
    _assert_text_untouched(row)


@pytest.mark.parametrize(
    "kind",
    [
        AIErrorKind.TIMEOUT,
        AIErrorKind.RATE_LIMITED,  # quota exhaustion is reported as RATE_LIMITED too
        AIErrorKind.INVALID_REQUEST,
        AIErrorKind.MALFORMED_OUTPUT,
        AIErrorKind.VALIDATION_ERROR,
        AIErrorKind.SERVER_ERROR,
        AIErrorKind.CONNECTION_ERROR,
    ],
)
async def test_other_provider_errors_are_never_retried(db_session, kind):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(ProviderError(kind, provider="OPENAI", model="m"))
    svc, *_ = _build(db_session, image_gen=gen)

    row = await _gen(svc, owner, loc)

    assert gen.calls == 1
    assert (row.image_status, row.image_error_kind) == ("FAILED", kind.value)
    _assert_text_untouched(row)


async def test_an_invalid_provider_image_is_not_retried(db_session):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(b"not an image")
    svc, *_ = _build(db_session, image_gen=gen)

    row = await _gen(svc, owner, loc)

    assert gen.calls == 1 and (row.image_status, row.image_error_kind) == ("FAILED", "INVALID_IMAGE")


async def test_a_storage_failure_after_a_good_image_is_not_retried(db_session):
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(make_image())
    svc, _img, _store, fake, _ = _build(db_session, image_gen=gen)
    fake.fail_upload = True

    row = await _gen(svc, owner, loc)

    assert gen.calls == 1 and (row.image_status, row.image_error_kind) == ("FAILED", "STORAGE_ERROR")


async def test_the_scene_only_image_still_passes_validation_and_storage(db_session):
    """The retry's image goes through the SAME pipeline: an invalid one is
    rejected, a storage failure is recorded, and neither triggers a third call."""
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), b"not an image")
    svc, *_ = _build(db_session, image_gen=gen)
    row = await _gen(svc, owner, loc)
    assert gen.calls == 2 and (row.image_status, row.image_error_kind) == ("FAILED", "INVALID_IMAGE")

    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), make_image())
    svc, _img, _store, fake, _ = _build(db_session, image_gen=gen)
    fake.fail_upload = True
    row = await _gen(svc, owner, loc)
    assert gen.calls == 2 and (row.image_status, row.image_error_kind) == ("FAILED", "STORAGE_ERROR")


async def test_the_retry_never_outlives_the_runs_chain_timeout(db_session, monkeypatch):
    """A hanging retry is cut at the run's remaining chain budget and recorded
    as a TIMEOUT; with no budget left the retry is not attempted at all."""
    monkeypatch.setattr(image_module, "_MIN_SAFE_SCENE_SECONDS", 0.1)
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), "hang")
    svc, img, *_ = _build(db_session, image_gen=gen)
    img._settings = img._settings.model_copy(update={"gmb_post_image_chain_timeout_seconds": 0.5})

    row = await _gen(svc, owner, loc)

    assert gen.calls == 2 and (row.image_status, row.image_error_kind) == ("FAILED", "TIMEOUT")
    assert row.image_latency_ms < 5000

    monkeypatch.setattr(image_module, "_MIN_SAFE_SCENE_SECONDS", 5.0)
    owner, loc = await _location(db_session)
    gen = ScriptedImageGenerator(_refusal(), make_image())
    svc, img, *_ = _build(db_session, image_gen=gen)
    img._settings = img._settings.model_copy(update={"gmb_post_image_chain_timeout_seconds": 1.0})
    row = await _gen(svc, owner, loc)
    assert gen.calls == 1 and (row.image_status, row.image_error_kind) == ("FAILED", "SAFETY_REFUSAL")


# ---------------------------------------------------------------- queued (worker) path
async def test_a_queued_job_retries_once_within_its_single_run(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    row = await _job_gen(_generation(db_session, settings, img), loc)
    assert row.image_status == "PENDING"

    gen = ScriptedImageGenerator(_refusal(), make_image())
    assert await _run_jobs(db_session, settings, gen, store=store) == 1
    await db_session.refresh(row)

    assert gen.calls == 2 and row.image_status == "SUCCEEDED" and row.image_attempt_count == 1  # one run
    assert _NO_PEOPLE in gen.prompts[1] and 'SERVICE: "Hair coloring"' in gen.prompts[1]
    assert await _run_jobs(db_session, settings, gen, store=store) == 0 and gen.calls == 2  # never again


async def test_a_queued_job_refused_twice_is_final_and_never_requeued(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    row = await _job_gen(_generation(db_session, settings, img), loc)

    gen = ScriptedImageGenerator(_refusal(), _refusal(), make_image())
    await _run_jobs(db_session, settings, gen, store=store)
    await db_session.refresh(row)
    assert gen.calls == 2 and (row.image_status, row.image_error_kind) == ("FAILED", "SAFETY_REFUSAL")

    # No outer mechanism multiplies the retry: the job is finished, later passes do nothing.
    assert await _run_jobs(db_session, settings, gen, store=store) == 0
    assert gen.calls == 2 and row.image_attempt_count == 1


# ---------------------------------------------------------------- inline series path + auto-approval
async def _series_draft(db, gen):
    settings = on(gmb_post_image_mode="remote")
    store, _fake = make_store(settings)
    loc = await _consented_location(db)
    series = await insert_series(db, loc, start_date=TOMORROW, approval_mode="AUTO")
    occ = await insert_occurrence(db, series, TOMORROW)
    svc = await graph(
        db, generator=DistinctTextGenerator(), settings=settings, store=store,
        image_service_factory=lambda s: GmbPostImageService(
            db=s, settings=settings, store=store, redis_client=FakeRedis(), generator=gen
        ),
    )
    await db.commit()
    assert await svc.run_generation(occ.id) == "generated"
    occ = await _reload(db, GmbPostSeriesOccurrence, occ.id)
    return occ, await _reload(db, GmbPostGenerationAttempt, occ.post_id)


async def test_series_refusal_then_success_auto_approves_with_the_photo(db_session):
    gen = ScriptedImageGenerator(_refusal(), make_image())
    occ, post = await _series_draft(db_session, gen)

    assert gen.calls == 2 and post.image_status == "SUCCEEDED"
    assert post.workflow_status == "APPROVED" and occ.status == O.SCHEDULED.value


async def test_series_double_refusal_holds_and_never_goes_text_only(db_session):
    gen = ScriptedImageGenerator(_refusal(), _refusal())
    occ, post = await _series_draft(db_session, gen)

    assert gen.calls == 2 and (post.image_status, post.image_error_kind) == ("FAILED", "SAFETY_REFUSAL")
    assert post.workflow_status == "GENERATED" and post.automation_hold_reason == "IMAGE_UNAVAILABLE"
    assert occ.status == O.AWAITING_APPROVAL.value and occ.schedule_id is None
