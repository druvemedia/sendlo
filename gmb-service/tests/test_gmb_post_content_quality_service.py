"""GMB-10C: DB-backed wiring tests — `GmbPostGenerationService._build_input`
must hand the model the location's Google-owned facts (category, address,
website) alongside the GMB-10B-2 selected topic, with no new Google call
and never the phone number. Structural assertions only.
"""

from __future__ import annotations

import uuid

import pytest

from app.models.enums import GmbPostType
from app.services.ai.post_prompts import build_post_messages
from app.services.ai.providers.template_post_generator import TemplateGMBPostGenerator
from tests.test_gmb_post_topic_selection_service import (
    RecordingGenerator,
    _client_with_services,
    _enabled_location,
    _make_service,
)

pytestmark = pytest.mark.asyncio


async def _generate(service, owner_id, location_id, *, topic=None):
    return await service.generate(
        user_id=owner_id, location_id=location_id, post_type=GmbPostType.UPDATE,
        topic=topic, details=None, cta_text=None, offer_details=None, event_details=None,
    )


def _haircut_client():
    client = _client_with_services(service_items=[{"structuredServiceItem": {"serviceTypeId": "haircut"}}])
    client.categories_by_name["categories/gcid:hair_salon"] = {
        "serviceTypes": [{"serviceTypeId": "haircut", "displayName": "Haircut"}]
    }
    return client


async def test_selected_google_service_and_location_facts_reach_the_model_input(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=_haircut_client())
    generator = RecordingGenerator()

    await _generate(_make_service(db_session, generator=generator), owner_id, location.id)

    inp = generator.last_input
    assert inp.topic == "Haircut"
    assert inp.google_category == "Hair Salon"
    assert inp.address == location.address
    assert inp.address and "Metropolis" in inp.address
    assert inp.website_uri == location.website_uri


async def test_prompt_built_from_service_input_contains_topic_and_location(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=_haircut_client())
    generator = RecordingGenerator()
    await _generate(_make_service(db_session, generator=generator), owner_id, location.id)

    _, user = build_post_messages(generator.last_input)

    assert '"topic": "Haircut"' in user
    assert '"google_category": "Hair Salon"' in user
    assert "Metropolis" in user
    assert "Skyra Salon" in user  # business name from the synced Google title


async def test_category_is_context_never_the_selected_topic(db_session):
    # GMB-11C: pre-11C the category became the topic here.
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)  # default fixture: no serviceItems
    generator = RecordingGenerator()

    await _generate(_make_service(db_session, generator=generator), owner_id, location.id)

    assert generator.last_input.topic is None
    assert generator.last_input.google_category == location.primary_category_name


async def test_manual_topic_still_overrides_the_selected_service(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=_haircut_client())
    generator = RecordingGenerator()

    await _generate(_make_service(db_session, generator=generator), owner_id, location.id, topic="Bridal Packages")

    assert generator.last_input.topic == "Bridal Packages"
    # location facts are still supplied for grounding
    assert generator.last_input.google_category == "Hair Salon"


async def test_phone_number_never_reaches_the_model_input(db_session):
    owner_id = uuid.uuid4()
    client = _haircut_client()
    client.profile_by_resource["locations/67890"]["phoneNumbers"] = {"primaryPhone": "+91 98765 43210"}
    location = await _enabled_location(db_session, owner_id, client=client)
    assert location.phone_number == "+91 98765 43210"  # the fact exists on the row...
    generator = RecordingGenerator()
    await _generate(_make_service(db_session, generator=generator), owner_id, location.id)

    system, user = build_post_messages(generator.last_input)
    assert "98765" not in user + system  # ...but never reaches the model


async def test_no_google_call_is_made_while_building_location_context(db_session):
    owner_id = uuid.uuid4()
    client = _haircut_client()
    location = await _enabled_location(db_session, owner_id, client=client)
    client.get_location_calls = 0
    client.get_categories_calls = 0

    await _generate(_make_service(db_session, generator=RecordingGenerator()), owner_id, location.id)

    assert client.get_location_calls == 0
    assert client.get_categories_calls == 0


async def test_input_snapshot_records_location_flags_not_contact_or_content(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=_haircut_client())

    row = await _generate(_make_service(db_session, generator=RecordingGenerator()), owner_id, location.id)

    snap = row.input_snapshot
    assert snap["has_google_category"] is True
    assert snap["has_address"] is True
    assert "phone" not in " ".join(snap)
    assert "Metropolis" not in str(snap)  # address text itself is not stored


async def test_template_provider_receives_the_same_selected_topic_end_to_end(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id, client=_haircut_client())

    row = await _generate(_make_service(db_session, generator=TemplateGMBPostGenerator()), owner_id, location.id)

    assert row.provider == "template"
    assert "Haircut" in row.body
    assert len(row.body) <= 1500
