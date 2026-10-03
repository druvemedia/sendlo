"""Service-layer tests for `GmbPostGenerationService` (AI-COMMON-4) — AI
post-content generation for one GMB location.

Run against the real migrated `gmb` schema via the rollback `db_session`
fixture, with an injected fake `GMBPostGenerator`. No HTTP.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
)
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.ai.post_router_generator import RouterGMBPostGenerator
from sendlo_ai import AdapterResult, AIErrorKind, ProviderError, ProviderPlan, ProviderRouter
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, ValidationException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


# ----------------------------------------------------------------------
# Fake generators
# ----------------------------------------------------------------------
class RecordingGenerator:
    def __init__(self, *, provider="fake", model="fake-1"):
        self.calls = 0
        self.last_input: GMBPostGenerationInput | None = None
        self._provider = provider
        self._model = model

    async def generate(self, inputs: GMBPostGenerationInput) -> GMBPostGenerationResult:
        self.calls += 1
        self.last_input = inputs
        text = f"An update from {inputs.business_name}!"
        return GMBPostGenerationResult(
            title=inputs.topic, body=text[: inputs.max_chars], cta_text=inputs.cta_text,
            provider=self._provider, model=self._model, prompt_tokens=11, completion_tokens=22,
        )


class RaisingGenerator:
    def __init__(self, exc: Exception):
        self._exc = exc
        self.calls = 0

    async def generate(self, inputs):  # noqa: ARG002
        self.calls += 1
        raise self._exc


class NotImplementedGenerator:
    async def generate(self, inputs):  # noqa: ARG002
        raise NotImplementedError("AI post generation is not configured (GMB_POST_AI_PROVIDER=none).")


# ----------------------------------------------------------------------
# Seeding
# ----------------------------------------------------------------------
async def _enabled_location(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    settings = get_settings()
    oauth_service = GmbOAuthService(
        settings=settings,
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=settings,
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    return await location_service.enable_location(user_id=user_id, location_id=locations[0].id)


def _make_service(db, *, generator) -> GmbPostGenerationService:
    return GmbPostGenerationService(
        db=db,
        settings=get_settings(),
        location_repo=GmbLocationRepository(db),
        context_repo=BusinessContextRepository(db),
        attempt_repo=GmbPostGenerationAttemptRepository(db),
        generator=generator,
    )


async def _rows_for_location(db, gmb_location_id):
    return list(
        await db.scalars(
            select(GmbPostGenerationAttempt)
            .where(GmbPostGenerationAttempt.gmb_location_id == gmb_location_id)
            .order_by(GmbPostGenerationAttempt.created_at)
        )
    )


# ----------------------------------------------------------------------
# 1: basic update-post generation
# ----------------------------------------------------------------------
async def test_generate_update_post_succeeds(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="New winter menu", details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.status == GmbPostGenerationStatus.SUCCEEDED
    assert generator.calls == 1
    rows = await _rows_for_location(db_session, location.id)
    assert len(rows) == 1


# ----------------------------------------------------------------------
# 2: business-context grounding
# ----------------------------------------------------------------------
async def test_business_context_grounds_the_input(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    await BusinessContextRepository(db_session).upsert(
        gmb_location_id=location.id, admin_id=None,
        business_name="Skyra Unisex Salon", category="Hair Salon",
        description="A full-service salon.", brand_tone="warm", sign_off="- Team Skyra",
    )
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert generator.last_input.business_name == "Skyra Unisex Salon"
    assert generator.last_input.category == "Hair Salon"
    assert generator.last_input.description == "A full-service salon."
    assert generator.last_input.brand_tone == "warm"
    assert generator.last_input.sign_off == "- Team Skyra"


# ----------------------------------------------------------------------
# 3-4: explicit post topic / explicit CTA data
# ----------------------------------------------------------------------
async def test_explicit_topic_and_cta_flow_into_input(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="New winter menu", details="Three new treatments added.", cta_text="Book Now",
        offer_details=None, event_details=None,
    )

    assert generator.last_input.topic == "New winter menu"
    assert generator.last_input.details == "Three new treatments added."
    assert generator.last_input.cta_text == "Book Now"


# ----------------------------------------------------------------------
# 6: missing optional business context
# ----------------------------------------------------------------------
async def test_falls_back_to_location_display_name_without_context(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert generator.last_input.business_name == location.display_name
    assert generator.last_input.category is None


# ----------------------------------------------------------------------
# 7: missing required data (domain contract — OFFER/EVENT need details)
# ----------------------------------------------------------------------
async def test_offer_without_offer_details_is_rejected(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ValidationException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.OFFER,
            topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
        )
    assert generator.calls == 0
    assert await _rows_for_location(db_session, location.id) == []


async def test_event_without_event_details_is_rejected(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ValidationException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.EVENT,
            topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
        )
    assert generator.calls == 0


async def test_offer_with_offer_details_succeeds(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.OFFER,
        topic=None, details=None, cta_text=None,
        offer_details="20% off all haircuts until Friday", event_details=None,
    )
    assert row.status == GmbPostGenerationStatus.SUCCEEDED
    assert generator.last_input.offer_details == "20% off all haircuts until Friday"


# ----------------------------------------------------------------------
# 8-9: malformed / excessive output rejection (via ProviderError from the
# router layer, mirroring test_gmb_reply_generation_service.py)
# ----------------------------------------------------------------------
async def test_malformed_output_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.MALFORMED_OUTPUT, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )

    rows = await _rows_for_location(db_session, location.id)
    assert len(rows) == 1
    assert rows[0].status == GmbPostGenerationStatus.FAILED
    assert rows[0].error_kind == "MALFORMED_OUTPUT"
    # GMB-11E: a bare ProviderError carries no validator detail -> nothing invented
    assert (rows[0].rejection_reason, rows[0].finish_reason) == (None, None)


async def test_excessive_output_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.VALIDATION_ERROR, provider="OPENAI"))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )

    rows = await _rows_for_location(db_session, location.id)
    assert rows[0].status == GmbPostGenerationStatus.FAILED
    assert rows[0].error_kind == "VALIDATION_ERROR"
    assert (rows[0].rejection_reason, rows[0].finish_reason) == (None, None)


# ----------------------------------------------------------------------
# 13: provider failure propagation through the common AI layer
# ----------------------------------------------------------------------
async def test_provider_timeout_records_failed_row(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RaisingGenerator(TimeoutError())
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )

    rows = await _rows_for_location(db_session, location.id)
    assert rows[0].status == GmbPostGenerationStatus.FAILED
    assert rows[0].error_kind == "TIMEOUT"


async def test_no_provider_configured_persists_nothing(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RaisingGenerator(ProviderError(AIErrorKind.NO_PROVIDER))
    service = _make_service(db_session, generator=generator)

    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )

    assert await _rows_for_location(db_session, location.id) == []


async def test_unconfigured_provider_persists_nothing(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_service(db_session, generator=NotImplementedGenerator())

    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )

    assert await _rows_for_location(db_session, location.id) == []


# ----------------------------------------------------------------------
# 12: forbidden topic handling — flows into the input for the prompt to enforce
# ----------------------------------------------------------------------
async def test_forbidden_topics_flow_into_input(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    await BusinessContextRepository(db_session).upsert(
        gmb_location_id=location.id, admin_id=None, forbidden_topics=["politics", "religion"],
    )
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert generator.last_input.forbidden_topics == ["politics", "religion"]


# ----------------------------------------------------------------------
# Ownership / listing / persistence
# ----------------------------------------------------------------------
async def test_other_user_cannot_generate_for_someone_elses_location(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_service(db_session, generator=RecordingGenerator())

    with pytest.raises(NotFoundException):
        await service.generate(
            user_id=uuid.uuid4(), location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
        )


async def test_get_and_list_scoped_to_owner(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_service(db_session, generator=RecordingGenerator())

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="x", details=None, cta_text=None, offer_details=None, event_details=None,
    )

    fetched = await service.get(user_id=owner_id, post_id=row.id)
    assert fetched.id == row.id

    with pytest.raises(NotFoundException):
        await service.get(user_id=uuid.uuid4(), post_id=row.id)

    posts, total = await service.list_for_location(
        user_id=owner_id, location_id=location.id, offset=0, limit=20
    )
    assert total == 1
    assert posts[0].id == row.id


async def test_each_generate_call_creates_an_independent_row(db_session):
    """No is_current/regenerate concept — every call is independent (see
    the service module's docstring)."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="first", details=None, cta_text=None, offer_details=None, event_details=None,
    )
    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="second", details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert generator.calls == 2
    rows = await _rows_for_location(db_session, location.id)
    assert len(rows) == 2


# ----------------------------------------------------------------------
# GMB-11E: rejection_reason / finish_reason persisted on FAILED attempts,
# end to end through the real router + validator (fake adapters, no network)
# ----------------------------------------------------------------------
class _Adapter:
    name = "OPENAI"

    def __init__(self, parsed: dict, *, finish: str | None) -> None:
        self._parsed, self._finish = parsed, finish
        self.calls = 0

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        return AdapterResult(
            text=json.dumps(self._parsed), parsed=self._parsed, model=model,
            prompt_tokens=10, completion_tokens=20, finish_reason=self._finish, request_id="r",
        )


def _router_generator(adapter: _Adapter) -> RouterGMBPostGenerator:
    router = ProviderRouter(plans=[ProviderPlan(adapter=adapter, model="m")], per_provider_seconds=15.0,
                            chain_seconds=45.0)
    return RouterGMBPostGenerator(router=router, max_output_tokens=700)


async def _generate_failing(db_session, adapter: _Adapter):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_service(db_session, generator=_router_generator(adapter))
    with pytest.raises(ExternalServiceException):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic="Hair Color", details=None, cta_text=None, offer_details=None, event_details=None,
        )
    [row] = await _rows_for_location(db_session, location.id)
    assert row.status == GmbPostGenerationStatus.FAILED
    return row


async def test_validation_rejection_persists_the_machine_readable_reason_and_finish_reason(db_session):
    thin = {"title": None, "body": "Hair color is great. Book today.", "cta_text": None, "topic_fit": "related"}
    row = await _generate_failing(db_session, _Adapter(thin, finish="stop"))
    assert row.error_kind == "VALIDATION_ERROR"  # coarse status unchanged
    assert row.rejection_reason == "insufficient_substance"
    assert row.finish_reason == "stop"


async def test_truncated_output_persists_truncation_and_length(db_session):
    row = await _generate_failing(db_session, _Adapter({"title": None, "body": "x" * 50, "cta_text": None},
                                                       finish="length"))
    assert row.error_kind == "MALFORMED_OUTPUT"
    assert (row.rejection_reason, row.finish_reason) == ("truncated_output", "length")


async def test_finish_reason_stays_null_when_the_provider_supplies_none(db_session):
    # a valid 12G-1 contract output (topic_fit present) whose body is too short
    too_short = {"title": None, "body": "Too thin.", "cta_text": None, "topic_fit": "related"}
    row = await _generate_failing(db_session, _Adapter(too_short, finish=None))
    assert row.rejection_reason == "too_short"
    assert row.finish_reason is None


async def test_successful_generation_leaves_the_new_fields_null(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    body = (
        "Planning a new hair color? Start by thinking about how much upkeep suits your routine and how bold a "
        "change you really want. A subtle shift is easier to maintain, while a dramatic change usually needs more "
        "planning. You can talk through your ideas with the team before anything is applied. Book a visit to plan "
        "your next look."
    )
    adapter = _Adapter({"title": "Hair color", "body": body, "cta_text": "Book a visit", "topic_fit": "related"},
                       finish="stop")
    service = _make_service(db_session, generator=_router_generator(adapter))

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="Hair Color", details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.status == GmbPostGenerationStatus.SUCCEEDED
    assert (row.error_kind, row.rejection_reason, row.finish_reason) == (None, None, None)
    assert adapter.calls == 1
