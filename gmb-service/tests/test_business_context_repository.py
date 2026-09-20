"""Repository + service tests for the Business Context write path, against the real migrated `gmb` schema.

Covers the two contract corrections in GMB-HARDEN-BE-1:

* D-1 — `language: null` means "reset to the persisted default (`en`)". The column is NOT NULL, so writing
  the `None` straight through raised an IntegrityError on an existing row (HTTP 500).
* D-2 — the request limits equal the real column widths (checked here against PostgreSQL itself).
"""

import uuid

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.models.business_context import DEFAULT_LANGUAGE, LANGUAGE_MAX_LENGTH, SHORT_TEXT_MAX_LENGTH
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.business_context_service import BusinessContextService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _location(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    account = await oauth_service.handle_callback(code="auth-code", state=url.split("state=")[1])
    location_service = LocationService(
        settings=get_settings(),
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    return (await location_service.discover_locations(user_id=user_id, account_id=account.id))[0]


def _service(db_session) -> BusinessContextService:
    return BusinessContextService(
        location_repo=GmbLocationRepository(db_session), context_repo=BusinessContextRepository(db_session)
    )


async def _persisted_language(db_session, location_id) -> str | None:
    """Reads the column straight from PostgreSQL (not the ORM identity map) after a flush."""
    return await db_session.scalar(
        text("select language from gmb.gmb_business_context where gmb_location_id = :id"), {"id": location_id}
    )


# ----------------------------------------------------------------------------------------- D-1
async def test_existing_context_language_null_resets_to_en(db_session):
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    service = _service(db_session)

    created = await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, language="hi")
    assert created.language == "hi"
    assert await _persisted_language(db_session, location.id) == "hi"

    # Previously: UPDATE ... SET language = NULL -> IntegrityError (NOT NULL) -> HTTP 500.
    updated = await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, language=None)

    assert updated.language == DEFAULT_LANGUAGE == "en"
    assert await _persisted_language(db_session, location.id) == "en"  # persisted as "en": NULL is never stored


async def test_language_null_does_not_keep_the_previous_language(db_session):
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    service = _service(db_session)
    await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, language="fr")

    updated = await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, language=None)

    assert updated.language != "fr"
    assert updated.language == "en"


async def test_first_creation_with_language_null_is_valid_and_en(db_session):
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)

    created = await _service(db_session).upsert(
        user_id=user_id, location_id=location.id, admin_id=None, language=None, business_name="Acme"
    )

    assert created.language == "en"
    assert created.business_name == "Acme"
    assert await _persisted_language(db_session, location.id) == "en"


async def test_omitting_language_leaves_it_unchanged(db_session):
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    service = _service(db_session)
    await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, language="hi")

    updated = await service.upsert(user_id=user_id, location_id=location.id, admin_id=None, business_name="Acme")

    assert updated.language == "hi"  # only an explicit null resets it


async def test_other_nullable_fields_still_clear_to_null(db_session):
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    service = _service(db_session)
    await service.upsert(
        user_id=user_id,
        location_id=location.id,
        admin_id=None,
        business_name="Acme",
        category="Cafe",
        description="d",
        brand_tone="warm",
        brand_instructions="i",
        forbidden_topics=["a"],
        preferred_phrases=["b"],
        sign_off="s",
        escalation_contact="e",
        language="hi",
    )

    cleared = await service.upsert(
        user_id=user_id,
        location_id=location.id,
        admin_id=None,
        business_name=None,
        category=None,
        description=None,
        brand_tone=None,
        brand_instructions=None,
        forbidden_topics=None,
        preferred_phrases=None,
        sign_off=None,
        escalation_contact=None,
        language=None,
    )

    for name in (
        "business_name",
        "category",
        "description",
        "brand_tone",
        "brand_instructions",
        "forbidden_topics",
        "preferred_phrases",
        "sign_off",
        "escalation_contact",
    ):
        assert getattr(cleared, name) is None, name  # nullable fields clear exactly as before
    assert cleared.language == "en"  # the one NOT NULL field resets instead


async def test_the_repository_itself_never_writes_null_language(db_session):
    """The invariant lives at the persistence boundary, so any caller of `upsert` is covered, not just the service."""
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    repo = BusinessContextRepository(db_session)
    await repo.upsert(gmb_location_id=location.id, admin_id=None, language="hi")

    row = await repo.upsert(gmb_location_id=location.id, admin_id=None, language=None)

    assert row.language == "en"


# ----------------------------------------------------------------------------------------- D-2
async def test_request_limits_match_the_real_table(db_session):
    """The schema limits are named constants shared with the model; this proves the MIGRATED table agrees."""
    rows = (
        await db_session.execute(
            text(
                """
                select a.attname, a.atttypmod, a.attnotnull
                from pg_attribute a
                join pg_class c on c.oid = a.attrelid
                join pg_namespace n on n.oid = c.relnamespace
                where n.nspname = 'gmb' and c.relname = 'gmb_business_context' and a.attnum > 0 and not a.attisdropped
                """
            )
        )
    ).all()
    typmod = {name: mod for name, mod, _ in rows}
    not_null = {name: nn for name, _, nn in rows}

    # varchar(n) / varchar(n)[] store n + 4 in atttypmod.
    for name in ("business_name", "category", "brand_tone", "sign_off", "escalation_contact"):
        assert typmod[name] - 4 == SHORT_TEXT_MAX_LENGTH, name
    for name in ("forbidden_topics", "preferred_phrases"):
        assert typmod[name] - 4 == SHORT_TEXT_MAX_LENGTH, name  # each ARRAY ELEMENT
    assert typmod["language"] - 4 == LANGUAGE_MAX_LENGTH
    assert not_null["language"] is True  # the column stays NOT NULL


async def test_maximum_length_values_really_persist_in_postgres(db_session):
    """255/16 is accepted by PostgreSQL itself, not just by the schema."""
    user_id = uuid.uuid4()
    location = await _location(db_session, user_id)
    long = "x" * SHORT_TEXT_MAX_LENGTH

    row = await _service(db_session).upsert(
        user_id=user_id,
        location_id=location.id,
        admin_id=None,
        business_name=long,
        category=long,
        brand_tone=long,
        sign_off=long,
        escalation_contact=long,
        forbidden_topics=[long, "y"],
        preferred_phrases=["z", long],
        language="x" * LANGUAGE_MAX_LENGTH,
    )

    assert row.business_name == long
    assert row.forbidden_topics == [long, "y"]
    assert row.language == "x" * LANGUAGE_MAX_LENGTH
