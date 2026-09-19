"""Service-layer tests for `AutomationSettingsService` — mainly the product
default (3-5 AUTO, 1-2 flagged) and the min<=max validation."""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import AutomationStatus
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.automation_settings_service import AutomationSettingsService
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ValidationException
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


async def _enabled_location(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=get_settings(),
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    return await location_service.enable_location(user_id=user_id, location_id=locations[0].id)


def _make_settings_service(db_session) -> AutomationSettingsService:
    return AutomationSettingsService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
    )


async def test_get_returns_product_default_for_new_location(db_session):
    user_id = uuid.uuid4()
    location = await _enabled_location(db_session, user_id)
    service = _make_settings_service(db_session)

    settings = await service.get(user_id=user_id, location_id=location.id)

    assert settings.status == AutomationStatus.AUTOMATION_ENABLED
    assert settings.auto_reply_min_rating == 3
    assert settings.auto_reply_max_rating == 5


async def test_update_rejects_min_greater_than_max(db_session):
    user_id = uuid.uuid4()
    location = await _enabled_location(db_session, user_id)
    service = _make_settings_service(db_session)

    with pytest.raises(ValidationException):
        await service.update(
            user_id=user_id,
            location_id=location.id,
            status=AutomationStatus.AUTOMATION_ENABLED,
            auto_reply_min_rating=5,
            auto_reply_max_rating=3,
        )


async def test_update_persists_new_range(db_session):
    user_id = uuid.uuid4()
    location = await _enabled_location(db_session, user_id)
    service = _make_settings_service(db_session)

    updated = await service.update(
        user_id=user_id,
        location_id=location.id,
        status=AutomationStatus.AUTOMATION_DISABLED,
        auto_reply_min_rating=4,
        auto_reply_max_rating=5,
    )

    assert updated.status == AutomationStatus.AUTOMATION_DISABLED
    assert updated.auto_reply_min_rating == 4
    assert updated.auto_reply_max_rating == 5
