"""GMB-12C: grounded image input, asynchronous interactive images, the image
job queue (claim / stale recovery / exhaustion) and image observability.

Fakes only: stub image generators, an in-memory MinIO, a fake Redis. No
provider, no Google call, no real storage. Committed-Postgres tests (real
sessions, real concurrency) clean up after themselves.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.enums import GmbPostType
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_owner_service_repository import GmbOwnerServiceRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.gmb_post_image_service import (
    GmbPostImageService,
    image_stale_pending_seconds,
    run_image_jobs_once,
)
from app.services.image.image_generators import GeneratedImage, RouterImageGenerator
from app.services.image.image_prompt import GMBPostImageInput, build_image_prompt
from app.services.image.media_eligibility import public_base_is_google_fetchable
from app.workers import post_series_worker
from sendlo_ai import AIErrorKind, ProviderError
from sendlo_shared.utils import utcnow
from tests.conftest import safe_close_redis_client
from tests.image_test_utils import FakeRedis, StubImageGenerator, make_image, make_store, settings_with
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup as cleanup_locations,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_topic_source import _HAIR_COLORING, _KERATIN, RecordingGenerator, _skyra

pytestmark = pytest.mark.asyncio

TODAY = date.today()


def _settings(mode="remote", **kw):
    return settings_with(gmb_post_image_mode=mode, gmb_post_image_job_concurrency=1, **kw)


def _image(db, settings, *, gen=None, defer=False, redis=None, store=None):
    store = store or make_store(settings)
    return GmbPostImageService(
        db=db, settings=settings, store=store[0], redis_client=redis or FakeRedis(), generator=gen,
        defer_remote=defer,
    ), store


def _generation(db, settings, image_service, text_gen=None):
    return GmbPostGenerationService(
        db=db, settings=settings, location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db), attempt_repo=GmbPostGenerationAttemptRepository(db),
        generator=text_gen or RecordingGenerator(), image_service=image_service,
    )


async def _gen(svc, loc, *, topic=None):
    return await svc.generate(
        user_id=loc.owner_id, location_id=loc.location_id, post_type=GmbPostType.UPDATE,
        topic=topic, details=None, cta_text=None, offer_details=None, event_details=None,
    )


async def _owner(db, loc, *items):
    await GmbOwnerServiceRepository(db).create_many(gmb_location_id=loc.location_id, items=list(items))


def _scope_for(session):
    @contextlib.asynccontextmanager
    async def scope():
        yield session

    return scope


async def _run_jobs(db, settings, gen, *, store=None, redis=None):
    store = store or make_store(settings)

    def factory(session):
        return GmbPostImageService(db=session, settings=settings, store=store[0], redis_client=redis or FakeRedis(),
                                   generator=gen)

    return await run_image_jobs_once(settings=settings, session_scope=_scope_for(db), service_factory=factory)


def _line(prompt: str, label: str) -> str | None:
    return next((l for l in prompt.splitlines() if l.startswith(f"{label}:")), None)


# ======================================================================
# GROUNDING
# ======================================================================
async def test_owner_service_name_and_description_reach_the_image_prompt(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _owner(db_session, loc, ("Facial", "Gentle cleanse and hydration"))
    settings, gen = _settings(), StubImageGenerator()
    # Google "Hair coloring" was never used and sorts first; use it once so the owner service is next.
    img, _ = _image(db_session, settings, gen=gen)
    await _gen(_generation(db_session, settings, img), loc)
    row = await _gen(_generation(db_session, settings, img), loc)

    assert (row.topic_kind, row.topic_label) == ("OWNER_SERVICE", "Facial")
    prompt = gen.prompts[-1]
    assert _line(prompt, "SUBJECT") == 'SUBJECT: "Facial"'
    assert _line(prompt, "SERVICE") == 'SERVICE: "Facial"'
    assert _line(prompt, "SERVICE DETAILS") == 'SERVICE DETAILS: "Gentle cleanse and hydration"'
    assert "Hair coloring" not in prompt  # only the selected service, never the list


async def test_google_service_with_its_description_reaches_the_image_prompt(db_session):
    loc = await _skyra(db_session, service_items=[_KERATIN])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen)

    row = await _gen(_generation(db_session, settings, img), loc)

    assert row.topic_kind == "GOOGLE_SERVICE_STRUCTURED"
    assert _line(gen.prompts[0], "SERVICE") == 'SERVICE: "Keratin treatment"'
    assert _line(gen.prompts[0], "SERVICE DETAILS") == 'SERVICE DETAILS: "Smoothing treatment for frizz-prone hair"'


async def test_category_is_context_only_and_labelled_so(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen)

    await _gen(_generation(db_session, settings, img), loc)

    prompt = gen.prompts[0]
    assert _line(prompt, "SUBJECT") == 'SUBJECT: "Hair coloring"'
    assert _line(prompt, "BUSINESS TYPE") == 'BUSINESS TYPE: "Beauty Parlour"'
    assert "BUSINESS TYPE is background context only" in prompt


async def test_manual_topic_is_the_subject_with_no_service_fact(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen)

    await _gen(_generation(db_session, settings, img), loc, topic="Wedding season prep")

    assert _line(gen.prompts[0], "SUBJECT") == 'SUBJECT: "Wedding season prep"'
    assert _line(gen.prompts[0], "SERVICE") is None and "Hair coloring" not in gen.prompts[0]


async def test_no_topic_never_falls_back_to_the_category(db_session):
    loc = await _skyra(db_session, service_items=[])  # category present, no services, no topic
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen)

    row = await _gen(_generation(db_session, settings, img), loc)

    assert row.topic_kind == "NONE" and row.body  # the text post is unchanged
    assert (row.image_status, row.image_error_kind) == ("SKIPPED", "NO_SUBJECT")
    assert gen.calls == 0


async def test_no_subject_is_skipped_immediately_on_the_deferred_path(db_session):
    loc = await _skyra(db_session, service_items=[])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen, defer=True)

    row = await _gen(_generation(db_session, settings, img), loc)

    assert (row.image_status, row.image_error_kind, row.image_started_at) == ("SKIPPED", "NO_SUBJECT", None)
    assert await _run_jobs(db_session, settings, gen) == 0 and gen.calls == 0  # never queued


def test_legacy_category_topic_and_none_are_not_a_subject():
    for kind, label in (("GOOGLE_PRIMARY_CATEGORY", "Beauty Parlour"), ("NONE", None), (None, "x")):
        inp = GMBPostImageInput.from_grounded(
            topic_kind=kind, topic_label=label, google_category="Beauty Parlour", brand_tone=None,
            service_name="Facial",
        )
        assert not inp.has_subject and inp.service_name is None


def test_service_fact_only_for_service_topic_kinds():
    manual = GMBPostImageInput.from_grounded(
        topic_kind="MANUAL", topic_label="Bridal", google_category=None, brand_tone=None, service_name="Facial",
    )
    assert manual.has_subject and manual.service_name is None


def test_service_description_is_stripped_of_prices_contacts_and_links():
    inp = GMBPostImageInput.from_grounded(
        topic_kind="OWNER_SERVICE", topic_label="Hair Coloring", google_category=None, brand_tone=None,
        service_name="Hair Coloring",
        service_description="Root touch-ups from ₹499! Call +91 98765 43210, www.skyra.example or a@b.co. 20% off",
    )
    d = inp.service_description
    for leaked in ("499", "98765", "www", "skyra.example", "@", "20%", "₹"):
        assert leaked not in d
    assert d.startswith("Root touch-ups from")
    prompt = build_image_prompt(inp)
    assert sum(1 for l in prompt.splitlines() if l.startswith("SERVICE DETAILS:")) == 1


async def test_history_never_reaches_the_image_prompt(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen)
    first = await _gen(_generation(db_session, settings, img), loc)
    first.body = "UNIQUEHISTORYMARKER balayage special"
    await db_session.flush()

    await _gen(_generation(db_session, settings, img), loc)

    assert all("UNIQUEHISTORYMARKER" not in p and "balayage" not in p for p in gen.prompts)


# ======================================================================
# ASYNC (interactive, remote)
# ======================================================================
async def test_interactive_remote_generation_only_queues_the_image(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen, defer=True)

    row = await _gen(_generation(db_session, settings, img), loc)

    assert row.body and gen.calls == 0  # the request never touched an image provider
    assert (row.image_status, row.image_started_at, row.image_attempt_count) == ("PENDING", None, 0)
    from app.schemas.post import GmbPostResponse

    data = GmbPostResponse.model_validate(row).model_dump(mode="json")
    assert data["image_status"] == "PENDING" and data["image_url"] is None
    for hidden in ("image_object_key", "image_started_at", "image_attempt_count", "image_rejection_reason"):
        assert hidden not in data


async def test_worker_runs_the_queued_image_to_success_with_observability(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, gen=StubImageGenerator(), defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    gen = StubImageGenerator()
    gen.generate_orig = gen.generate

    async def with_attempts(prompt):
        g = await gen.generate_orig(prompt)
        return GeneratedImage(data=g.data, mime_type=g.mime_type, provider=g.provider, model=g.model, attempts=2)

    gen.generate = with_attempts

    assert await _run_jobs(db_session, settings, gen, store=store) == 1
    await db_session.refresh(row)

    assert row.image_status == "SUCCEEDED" and row.image_object_key in store[1].objects
    assert row.image_attempt_count == 1 and row.image_started_at is not None
    assert row.image_latency_ms is not None and row.image_latency_ms >= 0
    assert (row.image_provider, row.image_provider_attempts) == ("OPENAI", 2)  # 2 = a fallback occurred
    assert row.image_rejection_reason is None and row.image_error_kind is None
    assert 'SERVICE: "Hair coloring"' in gen.prompts[0]  # worker re-resolved the same grounding
    assert await _run_jobs(db_session, settings, gen, store=store) == 0 and gen.calls == 1  # never again


async def test_worker_resolves_the_current_owner_service_description(db_session):
    loc = await _skyra(db_session, service_items=[])
    await _owner(db_session, loc, ("Facial", "Gentle cleanse"))
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    await _gen(_generation(db_session, settings, img), loc)
    gen = StubImageGenerator()

    await _run_jobs(db_session, settings, gen, store=store)

    assert 'SERVICE DETAILS: "Gentle cleanse"' in gen.prompts[0]


async def test_worker_failure_keeps_the_text_and_records_a_typed_failure(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    body = row.body
    gen = StubImageGenerator(exc=ProviderError(AIErrorKind.SAFETY_REFUSAL, provider="GEMINI", model="g-img"))

    await _run_jobs(db_session, settings, gen, store=store)
    await db_session.refresh(row)

    assert row.body == body and row.status.value == "SUCCEEDED" and row.workflow_status == "GENERATED"
    assert (row.image_status, row.image_error_kind) == ("FAILED", "SAFETY_REFUSAL")
    assert (row.image_provider, row.image_model) == ("GEMINI", "g-img")  # last provider tried
    assert row.image_rejection_reason is None  # a refusal is not an output rejection
    assert row.image_latency_ms is not None and store[1].objects == {}
    # FAILED is final. 2 calls = the refused call + Fix A's single scene-only retry, in ONE run; never a third.
    assert await _run_jobs(db_session, settings, gen, store=store) == 0 and gen.calls == 2


async def test_template_mode_stays_synchronous_even_on_the_api_path(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings(mode="template")
    img, _ = _image(db_session, settings, defer=True)

    row = await _gen(_generation(db_session, settings, img), loc)

    assert row.image_status == "SUCCEEDED" and row.image_provider == "template"
    assert row.image_attempt_count == 1 and row.image_provider_attempts is None


async def test_queued_job_after_mode_switched_off_is_finalized_as_disabled(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    img, _ = _image(db_session, _settings(), defer=True)
    row = await _gen(_generation(db_session, _settings(), img), loc)

    await _run_jobs(db_session, _settings(mode="off"), None)
    await db_session.refresh(row)

    assert (row.image_status, row.image_error_kind) == ("SKIPPED", "DISABLED")


async def test_published_post_is_never_given_a_late_image(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, _ = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    row.workflow_status = "PUBLISHED"
    await db_session.flush()
    gen = StubImageGenerator()

    await _run_jobs(db_session, settings, gen)
    await db_session.refresh(row)

    assert (row.image_status, row.image_error_kind, gen.calls) == ("SKIPPED", "POST_PUBLISHED", 0)


async def test_mode_off_and_no_image_service_are_unchanged(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings(mode="off")
    img, _ = _image(db_session, settings, defer=True)

    row = await _gen(_generation(db_session, settings, img), loc)
    legacy = await _gen(_generation(db_session, settings, None), loc)

    for r in (row, legacy):
        assert r.image_status is None and r.image_attempt_count == 0
        assert (r.image_started_at, r.image_rejection_reason, r.image_latency_ms, r.image_provider_attempts) == (
            None, None, None, None,
        )


# ======================================================================
# QUERY COUNT — the deferred request adds no service/history/provider work
# ======================================================================
async def test_deferred_request_adds_no_owner_service_or_history_query(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    await _owner(db_session, loc, ("Facial", None))
    settings, gen = _settings(), StubImageGenerator()
    img, _ = _image(db_session, settings, gen=gen, defer=True)
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append(statement)

    engine = db_session.sync_session.get_bind().engine
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        await _gen(_generation(db_session, settings, img), loc)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert sum("FROM gmb.gmb_owner_services" in s for s in statements) == 1  # the 11G query only
    assert sum("DISTINCT ON" in s and "topic_key" in s for s in statements) == 1
    assert gen.calls == 0


# ======================================================================
# DUPLICATE PROTECTION
# ======================================================================
async def test_claim_is_a_compare_and_swap(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, _ = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    repo = GmbPostGenerationAttemptRepository(db_session)
    now = utcnow()
    window = dict(stale_before=now - timedelta(seconds=600), created_after=now - timedelta(days=1), max_attempts=2)

    assert await repo.claim_image_job(attempt_id=row.id, now=now, **window) is True
    assert await repo.claim_image_job(attempt_id=row.id, now=now, **window) is False  # a live run is not stolen


async def test_locked_job_is_left_untouched(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, _ = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    gen = StubImageGenerator()

    assert await _run_jobs(db_session, settings, gen, redis=FakeRedis(allow=False)) == 0
    await db_session.refresh(row)

    assert (row.image_status, row.image_attempt_count, gen.calls) == ("PENDING", 0, 0)


async def test_succeeded_image_is_never_claimed_or_regenerated(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings, gen = _settings(), StubImageGenerator()
    img, store = _image(db_session, settings, gen=gen)
    row = await _gen(_generation(db_session, settings, img), loc)
    assert row.image_status == "SUCCEEDED"

    assert await img.run_job(row.id) == "claim_lost"
    await img.generate_for_attempt(row, location=await GmbLocationRepository(db_session).get_by_id(loc.location_id),
                                   context=None)
    assert gen.calls == 1 and store[1].uploads == 1


async def test_superseded_run_never_overwrites_the_newer_outcome(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    gen = StubImageGenerator()

    async def steal_then_generate(prompt):
        # while this run is at the provider, another run takes the job over
        await db_session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == row.id)
                                 .values(image_started_at=utcnow() + timedelta(seconds=1)))
        return GeneratedImage(data=make_image(), mime_type="image/jpeg", provider="OPENAI", model="m")

    gen.generate = steal_then_generate
    svc, _ = _image(db_session, settings, gen=gen, store=store)

    assert await svc.run_job(row.id) == "pending"
    await db_session.refresh(row)
    assert row.image_status == "PENDING"  # this run's SUCCEEDED write was refused


# ======================================================================
# STALE PENDING RECOVERY
# ======================================================================
async def _stale(db, row, *, count, age_seconds=3600):
    row.image_status = "PENDING"
    row.image_started_at = utcnow() - timedelta(seconds=age_seconds)
    row.image_attempt_count = count
    await db.flush()


async def test_stale_pending_from_a_dead_inline_run_is_recovered_once(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, gen=StubImageGenerator(exc=ProviderError(AIErrorKind.TIMEOUT)))
    row = await _gen(_generation(db_session, settings, img), loc)
    await _stale(db_session, row, count=1)  # e.g. the series worker died mid-run
    gen = StubImageGenerator()

    assert await _run_jobs(db_session, settings, gen, store=store) == 1
    await db_session.refresh(row)

    assert (row.image_status, row.image_attempt_count, gen.calls) == ("SUCCEEDED", 2, 1)


async def test_a_live_run_is_not_treated_as_stale(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, _ = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    await _stale(db_session, row, count=1, age_seconds=30)
    gen = StubImageGenerator()

    assert await _run_jobs(db_session, settings, gen) == 0 and gen.calls == 0
    await db_session.refresh(row)
    assert row.image_status == "PENDING"


async def test_exhausted_stale_job_is_finalized_failed_and_its_object_removed(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, store = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    await _stale(db_session, row, count=settings.gmb_post_image_max_attempts)
    key = store[0].key_for(row.id)
    store[1].objects[key] = b"left by a dead run"
    gen = StubImageGenerator()

    assert await _run_jobs(db_session, settings, gen, store=store) == 1
    await db_session.refresh(row)

    assert (row.image_status, row.image_error_kind, gen.calls) == ("FAILED", "RECOVERY_EXHAUSTED", 0)
    assert key not in store[1].objects and row.body
    assert await _run_jobs(db_session, settings, gen, store=store) == 0  # bounded: nothing further, ever


async def test_too_old_queued_job_is_finalized_instead_of_started(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings(gmb_post_image_job_max_age_seconds=60)
    img, _ = _image(db_session, settings, defer=True)
    row = await _gen(_generation(db_session, settings, img), loc)
    row.created_at = utcnow() - timedelta(hours=2)
    await db_session.flush()
    gen = StubImageGenerator()

    await _run_jobs(db_session, settings, gen)
    await db_session.refresh(row)

    assert (row.image_status, row.image_error_kind, gen.calls) == ("FAILED", "RECOVERY_EXHAUSTED", 0)


def test_stale_threshold_never_undercuts_a_live_provider_chain():
    s = settings_with(gmb_post_image_stale_pending_seconds=5)
    floor = int(s.gmb_post_image_chain_timeout_seconds) + int(s.gmb_post_publish_lock_ttl_margin_seconds) + 60
    assert image_stale_pending_seconds(s) == floor
    assert image_stale_pending_seconds(settings_with(gmb_post_image_stale_pending_seconds=10_000)) == 10_000


def test_defaults_are_bounded():
    s = settings_with()
    assert s.gmb_post_image_max_attempts == 2 and s.gmb_post_image_job_batch_size >= 1
    assert image_stale_pending_seconds(s) > s.gmb_post_image_chain_timeout_seconds


# ======================================================================
# OBSERVABILITY
# ======================================================================
async def test_invalid_image_stores_the_validation_reason(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    img, _ = _image(db_session, settings, gen=StubImageGenerator(data=make_image(50, 50)))

    row = await _gen(_generation(db_session, settings, img), loc)

    assert (row.image_status, row.image_error_kind, row.image_rejection_reason) == (
        "FAILED", "INVALID_IMAGE", "too_small",
    )
    assert row.image_provider == "OPENAI" and row.image_latency_ms is not None


async def test_router_output_rejection_reason_is_stored(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    settings = _settings()
    exc = ProviderError(AIErrorKind.VALIDATION_ERROR, provider="OPENAI", model="m", detail="blank_image")
    img, _ = _image(db_session, settings, gen=StubImageGenerator(exc=exc))

    row = await _gen(_generation(db_session, settings, img), loc)

    assert (row.image_error_kind, row.image_rejection_reason) == ("VALIDATION_ERROR", "blank_image")


# ======================================================================
# ROUTER — one chain per run, no second retry loop
# ======================================================================
async def test_router_generator_calls_the_chain_once_and_reports_attempts():
    from sendlo_ai.image_router import ImageRouterResult
    from sendlo_ai.providers.image_base import ImageResult

    class FakeRouter:
        def __init__(self, exc=None):
            self.calls, self.exc = 0, exc

        async def run(self, **kw):
            self.calls += 1
            if self.exc:
                raise self.exc
            return ImageRouterResult(
                result=ImageResult(data=make_image(), mime_type="image/jpeg", model="g", request_id=None),
                provider="GEMINI", model="g",
                attempts=2,
            )

    ok = FakeRouter()
    got = await RouterImageGenerator(router=ok, settings=settings_with()).generate("p")
    assert (ok.calls, got.attempts, got.provider) == (1, 2, "GEMINI")

    refused = FakeRouter(exc=ProviderError(AIErrorKind.SAFETY_REFUSAL))
    with pytest.raises(ProviderError):
        await RouterImageGenerator(router=refused, settings=settings_with()).generate("p")
    assert refused.calls == 1  # never retried around the router


# ======================================================================
# MEDIA — eligibility rules unchanged
# ======================================================================
@pytest.mark.parametrize("base,ok", [
    ("http://localhost/gmb-post-images", False),
    ("http://127.0.0.1/gmb-post-images", False),
    ("http://10.0.0.5/gmb-post-images", False),
    ("http://minio:9000/gmb-post-images", False),
    ("https://api.sendlo.app/gmb-post-images", True),
])
def test_public_url_eligibility_is_unchanged(base, ok):
    assert public_base_is_google_fetchable(base) is ok


# ======================================================================
# COMMITTED POSTGRES: real concurrency + the series worker
# ======================================================================
@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def test_two_concurrent_workers_run_one_image_chain(created):
    settings = _settings()
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=[_HAIR_COLORING])
        img, _ = _image(session, settings, defer=True)
        row = await _gen(_generation(session, settings, img), loc)
        post_id = row.id
    created.append(loc)
    store = make_store(settings)
    gen = StubImageGenerator()
    orig = gen.generate

    async def slow(prompt):
        await asyncio.sleep(0.2)
        return await orig(prompt)

    gen.generate = slow

    async def worker():
        async with database.session_scope() as session:
            # fail-open Redis on both: only the DB claim can keep them apart
            svc = GmbPostImageService(db=session, settings=settings, store=store[0],
                                      redis_client=FakeRedis(explode=True), generator=gen)
            return await svc.run_job(post_id)

    outcomes = sorted(await asyncio.gather(worker(), worker()))

    assert outcomes == ["claim_lost", "succeeded"]
    assert gen.calls == 1 and store[1].uploads == 1
    async with database.session_scope() as session:
        final = await session.get(GmbPostGenerationAttempt, post_id)
        assert (final.image_status, final.image_attempt_count) == ("SUCCEEDED", 1)


async def test_series_image_stays_inline_and_the_job_pass_never_repeats_it(created):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=[_HAIR_COLORING])
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(primary_category_name="Beauty Parlour"))
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1))
        await insert_occurrence(session, series, TODAY + timedelta(days=1))
    created.append(loc)
    settings = series_settings(
        gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0,
        gmb_post_image_mode="remote",
    )
    store = make_store(settings)
    gen = StubImageGenerator()

    await post_series_worker.run_once(settings=settings, generator=DistinctTextGenerator(), store=store[0],
                                      redis=FakeRedis(), image_generator=gen)
    await post_series_worker.run_once(settings=settings, generator=DistinctTextGenerator(), store=store[0],
                                      redis=FakeRedis(), image_generator=gen)

    assert gen.calls == 1  # one occurrence -> one image chain, generated inline by the series path
    async with database.session_scope() as session:
        rows = list(await session.scalars(select(GmbPostGenerationAttempt).where(
            GmbPostGenerationAttempt.gmb_location_id == loc.location_id)))
    assert [(r.image_status, r.image_attempt_count) for r in rows] == [("SUCCEEDED", 1)]
    assert 'SERVICE: "Hair coloring"' in gen.prompts[0]


async def test_series_worker_pass_runs_queued_interactive_images(created):
    settings = series_settings(gmb_post_image_mode="remote", gmb_post_image_job_concurrency=1)
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=[_HAIR_COLORING])
        img, _ = _image(session, settings, defer=True)
        post_id = (await _gen(_generation(session, settings, img), loc)).id
    created.append(loc)
    store = make_store(settings)
    gen = StubImageGenerator()

    work = await post_series_worker.run_once(settings=settings, generator=DistinctTextGenerator(), store=store[0],
                                             redis=FakeRedis(), image_generator=gen)

    assert work >= 1 and gen.calls == 1
    async with database.session_scope() as session:
        assert (await session.get(GmbPostGenerationAttempt, post_id)).image_status == "SUCCEEDED"
