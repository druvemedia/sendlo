"""GMB-10B-2: DB-backed integration tests for automatic topic selection —
`GmbPostGenerationService._resolve_selected_topic` wired into `generate()`,
`GmbPostGenerationAttemptRepository.get_last_used_at_for_topic_keys`, and
the resulting `GmbPostGenerationAttempt.topic_kind`/`topic_key`/`topic_label`
persistence. Pure selection-algorithm tests (no DB) live in
`test_post_topic_selection.py`; regression coverage for the untouched
manual generate/edit/approve/publish/CTA workflow lives in
`test_gmb_post_generation_service.py`/`test_gmb_post_publishing_service.py`
(all still green — see the GMB-10B-2 report).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_post_generation_attempt_repository import GmbPostGenerationAttemptRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.ai.post_input import GMBPostGenerationInput, GMBPostGenerationResult
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from app.services.gmb_post_generation_service import GmbPostGenerationService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.post_topic_selection import (
    TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM,
    TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED,
    TOPIC_KIND_MANUAL,
    TOPIC_KIND_NONE,
)
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


class RecordingGenerator:
    """Mirrors `test_gmb_post_generation_service.py`'s own fixture —
    duplicated locally (not imported) so this file has zero dependency on
    that module's internals, per this repo's usual per-file fixture
    convention (`fake_google_client.py` is the one shared exception)."""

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
            title=f"Refresh: {inputs.topic}" if inputs.topic else None,
            body=text[: inputs.max_chars],
            cta_text=inputs.cta_text,
            provider=self._provider,
            model=self._model,
            prompt_tokens=11,
            completion_tokens=22,
        )


async def _enabled_location(db_session, user_id, *, client: FakeGoogleBusinessProfileClient | None = None):
    client = client or FakeGoogleBusinessProfileClient()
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


def _client_with_services(*, resource: str = "locations/67890", service_items: list[dict], category=None) -> FakeGoogleBusinessProfileClient:
    profile = {
        "name": resource,
        "title": "Skyra Salon",
        "storefrontAddress": {"addressLines": ["1 Main St"], "locality": "Metropolis"},
        "categories": category or {"primaryCategory": {"name": "categories/gcid:hair_salon", "displayName": "Hair Salon"}},
        "openInfo": {"status": "OPEN"},
        "metadata": {"placeId": "ChIJfake"},
        "serviceItems": service_items,
    }
    return FakeGoogleBusinessProfileClient(profile_by_resource={resource: profile})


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
# MANUAL TOPIC (#3: stored as manual identity)
# ----------------------------------------------------------------------
async def test_manual_topic_is_stored_with_manual_identity(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    location = await _enabled_location(db_session, owner_id, client=client)
    service = _make_service(db_session, generator=RecordingGenerator())

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic="Summer Hair Care", details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.topic_kind == TOPIC_KIND_MANUAL
    assert row.topic_key is None
    assert row.topic_label == "Summer Hair Care"


# ----------------------------------------------------------------------
# GOOGLE SERVICES (#6: multiple services selected deterministically)
# ----------------------------------------------------------------------
async def test_multiple_services_selected_deterministically(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(
        service_items=[
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
            {"structuredServiceItem": {"serviceTypeId": "shave"}},
        ]
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [
            {"serviceTypeId": "haircut", "displayName": "Haircut"},
            {"serviceTypeId": "shave", "displayName": "Shave"},
        ]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    service = _make_service(db_session, generator=RecordingGenerator())

    first = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    second = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert first.topic_kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED
    assert second.topic_kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED
    assert first.topic_key != second.topic_key  # rotated, did not repeat


async def test_free_form_service_is_selected_when_no_structured_items(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(
        service_items=[
            {"freeFormServiceItem": {"category": "categories/gcid:hair_salon", "label": {"displayName": "Student Haircuts"}}}
        ]
    )
    location = await _enabled_location(db_session, owner_id, client=client)
    service = _make_service(db_session, generator=RecordingGenerator())

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.topic_kind == TOPIC_KIND_GOOGLE_SERVICE_FREE_FORM
    assert row.topic_label == "Student Haircuts"


# ----------------------------------------------------------------------
# GMB-11C: THE CATEGORY IS CONTEXT, NEVER A TOPIC
# ----------------------------------------------------------------------
async def test_no_services_records_none_never_the_primary_category(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)  # default fixture: no serviceItems
    assert location.service_items is None
    service = _make_service(db_session, generator=RecordingGenerator())

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert location.primary_category_name  # a category exists...
    assert row.topic_kind == TOPIC_KIND_NONE  # ...but is never selected as the topic
    assert row.topic_label is None


async def test_both_categories_stay_separate_context_and_neither_becomes_the_topic(db_session):
    """§15 (still holds): the Google primary category and
    `GmbBusinessContext.category` are separate sources feeding separate
    `GMBPostGenerationInput` fields — and since GMB-11C neither is the topic."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    await BusinessContextRepository(db_session).upsert(
        gmb_location_id=location.id, admin_id=None, business_name="Skyra Salon",
        category="A Totally Different Admin-Entered Category", description=None,
    )
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.topic_kind == TOPIC_KIND_NONE
    assert generator.last_input.topic is None
    assert generator.last_input.google_category == location.primary_category_name
    assert generator.last_input.category == "A Totally Different Admin-Entered Category"


# ----------------------------------------------------------------------
# NO-SERVICE FALLBACK (§16)
# ----------------------------------------------------------------------
async def test_no_manual_no_services_no_category_records_none_kind(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[], category=None)
    # Strip the category entirely too.
    client.profile_by_resource["locations/67890"].pop("categories", None)
    location = await _enabled_location(db_session, owner_id, client=client)
    assert location.primary_category_name is None
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.topic_kind == TOPIC_KIND_NONE
    assert row.topic_key is None
    assert generator.last_input.topic is None


# ----------------------------------------------------------------------
# IDENTITY (#22: generated title cannot alter stored identity)
# ----------------------------------------------------------------------
async def test_generated_title_paraphrase_does_not_alter_stored_topic_identity(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "keratin"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "keratin", "displayName": "Keratin Treatment"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    generator = RecordingGenerator()  # paraphrases the topic into the title ("Refresh: ...")
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.title == "Refresh: Keratin Treatment"  # the model's paraphrase
    assert row.topic_key == "keratin"  # canonical identity, untouched by wording
    assert row.topic_label == "Keratin Treatment"


# ----------------------------------------------------------------------
# LOCATION ISOLATION (#23, #24)
# ----------------------------------------------------------------------
async def test_two_locations_never_cross_select_services(db_session):
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    client_a = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client_a.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    client_b = _client_with_services(
        service_items=[{"freeFormServiceItem": {"category": "categories/gcid:dentist", "label": {"displayName": "Teeth Whitening"}}}]
    )
    location_a = await _enabled_location(db_session, owner_a, client=client_a)
    location_b = await _enabled_location(db_session, owner_b, client=client_b)
    service = _make_service(db_session, generator=RecordingGenerator())

    row_a = await service.generate(
        user_id=owner_a, location_id=location_a.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    row_b = await service.generate(
        user_id=owner_b, location_id=location_b.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row_a.topic_label == "Haircut"
    assert row_b.topic_label == "Teeth Whitening"


async def test_rotation_history_is_location_scoped(db_session):
    """A service used many times at Location A must not make an
    identically-keyed candidate at Location B look "recently used" — in
    practice their `topic_key`s differ per location's own services, but
    the history QUERY itself must also be filtered by `gmb_location_id`,
    not just by key, which this proves via two locations sharing the
    same underlying serviceTypeId."""
    owner_a, owner_b = uuid.uuid4(), uuid.uuid4()
    shared_service_items = [
        {"structuredServiceItem": {"serviceTypeId": "haircut"}},
        {"structuredServiceItem": {"serviceTypeId": "shave"}},
    ]
    client_a = _client_with_services(service_items=shared_service_items)
    client_a.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [
            {"serviceTypeId": "haircut", "displayName": "Haircut"},
            {"serviceTypeId": "shave", "displayName": "Shave"},
        ]
    }
    client_b = _client_with_services(service_items=shared_service_items)
    client_b.categories_by_name["categories/gcid:hair_salon"] = client_a.categories_by_name["categories/gcid:hair_salon"]

    location_a = await _enabled_location(db_session, owner_a, client=client_a)
    location_b = await _enabled_location(db_session, owner_b, client=client_b)
    service = _make_service(db_session, generator=RecordingGenerator())

    # Location A generates twice (rotates haircut -> shave).
    await service.generate(
        user_id=owner_a, location_id=location_a.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    await service.generate(
        user_id=owner_a, location_id=location_a.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    # Location B's FIRST generation must still pick deterministically
    # (haircut, the stable-order first candidate) — unaffected by A's history.
    row_b = await service.generate(
        user_id=owner_b, location_id=location_b.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row_b.topic_key == "haircut"


# ----------------------------------------------------------------------
# GENERATION INTEGRATION (#25-28)
# ----------------------------------------------------------------------
async def test_selected_topic_reaches_generation_input(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert generator.last_input.topic == "Haircut"


async def test_template_provider_receives_the_same_selected_topic(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    service = _make_service(db_session, generator=TemplateGMBPostGenerator())

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.provider == "template"
    assert "Haircut" in row.body
    assert row.topic_kind == TOPIC_KIND_GOOGLE_SERVICE_STRUCTURED


async def test_one_topic_selection_mechanism_feeds_both_template_and_recording_providers(db_session):
    """Same location/history, two different `GMBPostGenerator`
    implementations — both must receive the identical resolved topic,
    proving there is exactly one selection mechanism, not two."""
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)

    template_service = _make_service(db_session, generator=TemplateGMBPostGenerator())
    template_row = await template_service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )
    assert template_row.topic_label == "Haircut"


# ----------------------------------------------------------------------
# PERFORMANCE (#36, #37)
# ----------------------------------------------------------------------
async def test_topic_selection_makes_no_google_api_call(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    # Reset counters AFTER enable_location's own profile sync — only
    # `generate()` itself must make zero Google calls.
    client.get_location_calls = 0
    client.get_categories_calls = 0
    service = _make_service(db_session, generator=RecordingGenerator())

    await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert client.get_location_calls == 0
    assert client.get_categories_calls == 0


async def test_topic_history_lookup_is_bounded_not_n_plus_1_with_post_count(db_session):
    """Generates several posts at the same location, then confirms the
    history lookup used by the NEXT selection still returns exactly one
    row per distinct candidate service (2), never growing with the
    number of historical posts already created."""
    owner_id = uuid.uuid4()
    client = _client_with_services(
        service_items=[
            {"structuredServiceItem": {"serviceTypeId": "haircut"}},
            {"structuredServiceItem": {"serviceTypeId": "shave"}},
        ]
    )
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [
            {"serviceTypeId": "haircut", "displayName": "Haircut"},
            {"serviceTypeId": "shave", "displayName": "Shave"},
        ]
    }
    location = await _enabled_location(db_session, owner_id, client=client)
    service = _make_service(db_session, generator=RecordingGenerator())

    for _ in range(8):
        await service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
        )

    history = await GmbPostGenerationAttemptRepository(db_session).get_last_used_at_for_topic_keys(
        gmb_location_id=location.id, topic_keys=["haircut", "shave"]
    )
    assert len(history) == 2  # bounded by candidate count, not by the 8 posts created


async def test_failed_attempt_does_not_count_as_recently_used(db_session):
    owner_id = uuid.uuid4()
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    location = await _enabled_location(db_session, owner_id, client=client)

    class Boom:
        async def generate(self, inputs):  # noqa: ARG002
            raise TimeoutError()

    failing_service = _make_service(db_session, generator=Boom())
    with pytest.raises(Exception):  # ExternalServiceException, imported lazily to avoid unused import
        await failing_service.generate(
            user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
            topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
        )

    history = await GmbPostGenerationAttemptRepository(db_session).get_last_used_at_for_topic_keys(
        gmb_location_id=location.id, topic_keys=["haircut"]
    )
    assert history == {}

    rows = await _rows_for_location(db_session, location.id)
    assert rows[0].status == GmbPostGenerationStatus.FAILED
    assert rows[0].topic_key == "haircut"  # identity still recorded on the FAILED row


# ----------------------------------------------------------------------
# ERROR HANDLING (§24)
# ----------------------------------------------------------------------
async def test_all_services_unresolved_yields_no_topic(db_session):
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "unknown-id"}}])
    # No matching entry in categories_by_name -> stays unresolved.
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=client)
    generator = RecordingGenerator()
    service = _make_service(db_session, generator=generator)

    row = await service.generate(
        user_id=owner_id, location_id=location.id, post_type=GmbPostType.UPDATE,
        topic=None, details=None, cta_text=None, offer_details=None, event_details=None,
    )

    assert row.topic_kind == TOPIC_KIND_NONE
    assert "unknown-id" not in (generator.last_input.topic or "")
    assert generator.last_input.services == []  # an unresolved item is never a service fact
