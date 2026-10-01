"""GMB-11F: pre-generation failures are reported as what they are.

The Sept-29 Skyra case: an AUTO series at a location with no Google services is
refused by the GMB-11C guard BEFORE any AI call — no attempt row, no post — but
the occurrence only said "Draft generation failed (ValidationException)". It now
carries a stable `generation_block_reason` (`NO_TOPIC_AVAILABLE`) and a plain
message, while retry/breaker behaviour, AI/provider failures and GMB-11E
content-validation failures are all unchanged. Fake generators only.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.core.redis import redis_client
from app.db.session import database
from app.models.enums import GmbPostGenerationBlockReason
from app.models.gmb_location import GmbLocation
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesOccurrence
from app.schemas.post_series import GmbPostSeriesOccurrenceResponse
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from app.services.gmb_post_generation_service import GenerationBlockedError
from app.workers import post_series_worker
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter
from sendlo_shared.exceptions import ValidationException
from tests.conftest import safe_close_redis_client
from tests.series_test_utils import (
    DistinctTextGenerator,
    SeededLocation,
    cleanup as cleanup_locations,
    insert_occurrence,
    insert_series,
    seed_location,
    series_settings,
)
from tests.test_gmb_post_topic_source import _HAIR_COLORING, RecordingGenerator, _generate, _skyra

pytestmark = pytest.mark.asyncio

TODAY = date.today()
NO_TOPIC = GmbPostGenerationBlockReason.NO_TOPIC_AVAILABLE.value


# ======================================================================
# GENERATION SERVICE (rolled-back session)
# ======================================================================
async def test_auto_no_topic_no_services_raises_a_structured_block_before_any_ai_call(db_session, caplog):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()

    with caplog.at_level(logging.INFO), pytest.raises(GenerationBlockedError) as exc:
        await _generate(db_session, loc, gen, require_topic=True)

    assert exc.value.block_reason is GmbPostGenerationBlockReason.NO_TOPIC_AVAILABLE
    assert isinstance(exc.value, ValidationException)  # unchanged HTTP/exception semantics
    assert gen.calls == 0
    rows = await db_session.scalars(
        select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
    )
    assert list(rows) == []  # no fake attempt row for a request that never reached a provider
    [record] = [r for r in caplog.records if r.getMessage() == "gmb_post_generation.no_topic"]
    assert record.reason == NO_TOPIC


async def test_auto_with_a_service_is_unchanged(db_session):
    loc = await _skyra(db_session, service_items=[_HAIR_COLORING])
    gen = RecordingGenerator()
    row = await _generate(db_session, loc, gen, require_topic=True)
    assert row.topic_label == "Hair coloring" and gen.calls == 1


async def test_manual_topic_without_services_is_unchanged(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()
    row = await _generate(db_session, loc, gen, topic="Hair Color", require_topic=True)
    assert row.topic_label == "Hair Color" and gen.calls == 1


async def test_interactive_topic_optional_flow_is_unchanged(db_session):
    loc = await _skyra(db_session, service_items=[])
    gen = RecordingGenerator()
    row = await _generate(db_session, loc, gen)  # require_topic defaults to False
    assert row.topic_kind == "NONE" and gen.calls == 1


# ======================================================================
# SERIES (real committed Postgres, same posture as the series worker tests)
# ======================================================================
@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup_locations(session, *rows)
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed(created, *, service_items, occurrences=1, **series_fields):
    async with database.session_scope() as session:
        loc = await seed_location(session, service_items=service_items)
        await session.execute(
            update(GmbLocation).where(GmbLocation.id == loc.location_id).values(primary_category_name="Beauty Parlour")
        )
        series = await insert_series(session, loc, start_date=TODAY + timedelta(days=1), **series_fields)
        occs = [await insert_occurrence(session, series, TODAY + timedelta(days=1 + i)) for i in range(occurrences)]
    created.append(loc)
    return loc, series, occs


def _settings(**overrides):
    return series_settings(gmb_post_series_min_generation_lead_seconds=60, gmb_post_series_horizon_days=0, **overrides)


async def _occ(occ_id) -> GmbPostSeriesOccurrence:
    async with database.session_scope() as session:
        return await session.get(GmbPostSeriesOccurrence, occ_id)


async def _make_retry_due(occ_id) -> None:
    async with database.session_scope() as session:
        await session.execute(update(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.id == occ_id)
                              .values(next_generation_at=datetime.now(timezone.utc) - timedelta(minutes=1)))


async def _attempts(loc) -> list[GmbPostGenerationAttempt]:
    async with database.session_scope() as session:
        return list(await session.scalars(
            select(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.gmb_location_id == loc.location_id)
        ))


async def test_skyra_like_series_block_is_persisted_and_retry_is_unchanged(created):
    loc, _, [occ] = await _seed(created, service_items=None)
    gen = DistinctTextGenerator()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    fresh = await _occ(occ.id)
    assert gen.calls == 0 and await _attempts(loc) == []  # no AI call, no attempt row, no post
    assert (fresh.status, fresh.failure_reason, fresh.generation_attempts, fresh.post_id) == (
        "PENDING_GENERATION", "GENERATION_RETRY", 1, None,
    )
    assert fresh.next_generation_at is not None  # the existing retry delay still applies
    assert fresh.generation_block_reason == NO_TOPIC
    assert "ValidationException" not in fresh.failure_message
    assert fresh.failure_message.startswith("Generation blocked: no topic is available for this Auto series")
    # the API contract carries the code for the frontend
    assert GmbPostSeriesOccurrenceResponse.model_validate(fresh).generation_block_reason == NO_TOPIC

    await _make_retry_due(occ.id)
    await post_series_worker.run_once(settings=_settings(), generator=gen)

    again = await _occ(occ.id)  # the reason survives the retry transition
    assert (again.generation_attempts, again.failure_reason, again.generation_block_reason) == (
        2, "GENERATION_RETRY", NO_TOPIC,
    )


async def test_final_failure_keeps_the_reason_and_the_breaker_is_unchanged(created):
    loc, series, occs = await _seed(created, service_items=None, occurrences=3)
    settings = _settings(gmb_post_series_generation_max_attempts=1, gmb_post_series_breaker_threshold=3)

    for _ in occs:  # per-location cap: one occurrence per pass
        await post_series_worker.run_once(settings=settings, generator=DistinctTextGenerator())

    for o in occs:
        fresh = await _occ(o.id)
        assert (fresh.status, fresh.failure_reason, fresh.generation_block_reason) == (
            "GENERATION_FAILED", "GENERATION_FAILED", NO_TOPIC,
        )
    async with database.session_scope() as session:
        s = await session.get(GmbPostSeries, series.id)
    assert (s.status, s.paused_reason) == ("PAUSED", "CONSECUTIVE_FAILURES")  # 3 consecutive -> breaker, as before


async def test_auto_series_with_a_service_reaches_ai_and_has_no_block_reason(created):
    loc, _, [occ] = await _seed(created, service_items=[_HAIR_COLORING])
    gen = DistinctTextGenerator()

    await post_series_worker.run_once(settings=_settings(), generator=gen)

    fresh = await _occ(occ.id)
    assert gen.calls == 1 and fresh.status == "AWAITING_APPROVAL"
    assert fresh.generation_block_reason is None
    [row] = await _attempts(loc)
    assert row.topic_label == "Hair coloring"


async def test_a_later_successful_try_clears_the_block_reason(created):
    loc, _, [occ] = await _seed(created, service_items=None)
    await post_series_worker.run_once(settings=_settings(), generator=DistinctTextGenerator())
    assert (await _occ(occ.id)).generation_block_reason == NO_TOPIC

    async with database.session_scope() as session:  # the owner's profile now has a service
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(service_items=[_HAIR_COLORING]))
    await _make_retry_due(occ.id)
    await post_series_worker.run_once(settings=_settings(), generator=DistinctTextGenerator())

    fresh = await _occ(occ.id)
    assert (fresh.status, fresh.generation_block_reason, fresh.failure_message) == ("AWAITING_APPROVAL", None, None)


class _ProviderFailing:
    calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        raise ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI")


async def test_a_provider_failure_stays_an_ai_failure_and_replaces_an_earlier_block(created):
    loc, _, [occ] = await _seed(created, service_items=None)
    await post_series_worker.run_once(settings=_settings(), generator=DistinctTextGenerator())
    assert (await _occ(occ.id)).generation_block_reason == NO_TOPIC

    async with database.session_scope() as session:
        await session.execute(update(GmbLocation).where(GmbLocation.id == loc.location_id)
                              .values(service_items=[_HAIR_COLORING]))
    await _make_retry_due(occ.id)
    gen = _ProviderFailing()
    await post_series_worker.run_once(settings=_settings(), generator=gen)

    fresh = await _occ(occ.id)
    assert gen.calls == 1
    assert fresh.generation_block_reason is None  # never mapped to NO_TOPIC_AVAILABLE
    assert fresh.failure_reason == "GENERATION_RETRY"
    assert fresh.failure_message == "Draft generation failed (ExternalServiceException)"  # unchanged presentation
    [row] = await _attempts(loc)
    assert (row.status.value, row.error_kind, row.rejection_reason) == ("FAILED", "RATE_LIMITED", None)


class _ThinAdapter:
    name = "OPENAI"

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        parsed = {"title": None, "body": "Hair color is great. Book today.", "cta_text": None}
        return AdapterResult(text=json.dumps(parsed), parsed=parsed, model=model, prompt_tokens=1,
                             completion_tokens=1, finish_reason="stop", request_id="r")


async def test_a_content_validation_failure_stays_on_the_attempt_not_the_occurrence(created):
    loc, _, [occ] = await _seed(created, service_items=[_HAIR_COLORING])
    router = ProviderRouter(plans=[ProviderPlan(adapter=_ThinAdapter(), model="m")], per_provider_seconds=15.0,
                            chain_seconds=45.0)

    await post_series_worker.run_once(settings=_settings(),
                                      generator=RouterGMBPostGenerator(router=router, max_output_tokens=700))

    fresh = await _occ(occ.id)
    assert fresh.generation_block_reason is None
    [row] = await _attempts(loc)
    assert (row.error_kind, row.rejection_reason, row.finish_reason) == (
        "VALIDATION_ERROR", "insufficient_substance", "stop",
    )  # GMB-11E observability unchanged


def test_older_rows_without_the_field_still_deserialize():
    base = dict(
        id="00000000-0000-0000-0000-000000000001", series_id="00000000-0000-0000-0000-000000000002",
        occurrence_date="2026-10-01", scheduled_local="2026-10-01T09:00", scheduled_for="2026-10-01T03:30:00Z",
        time_zone="Asia/Kolkata", dst_adjusted=False, status="PENDING_GENERATION", post_id=None, schedule_id=None,
        failure_reason=None, failure_message=None, created_at="2026-09-29T00:00:00Z",
        updated_at="2026-09-29T00:00:00Z",
    )
    assert GmbPostSeriesOccurrenceResponse.model_validate(base).generation_block_reason is None
    dumped = GmbPostSeriesOccurrenceResponse.model_validate({**base, "generation_block_reason": None}).model_dump()
    assert dumped["generation_block_reason"] is None
