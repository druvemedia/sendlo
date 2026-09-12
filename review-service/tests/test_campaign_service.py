"""Service-layer tests for the console CRUD chain
(business -> location -> campaign), run against the real migrated `review`
schema via the rollback `db_session` fixture.

Covers campaign creation (opaque token + public URL), the effective
Google-review-URL fallback, activate/deactivate, and — the important one —
cross-user ownership isolation: user B must never see or mutate user A's
campaign.
"""

import uuid

import pytest

from app.core.config import get_settings
from app.models.enums import CampaignType
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.location_service import LocationService
from sendlo_shared.exceptions import NotFoundException, ValidationException

pytestmark = pytest.mark.asyncio


def _services(db):
    return (
        BusinessService(business_repo=BusinessRepository(db)),
        LocationService(business_repo=BusinessRepository(db), location_repo=LocationRepository(db)),
        CampaignService(
            settings=get_settings(),
            business_repo=BusinessRepository(db),
            location_repo=LocationRepository(db),
            campaign_repo=CampaignRepository(db),
        ),
    )


async def _seed_location(db, *, user_id, google_review_url=None):
    biz_s, loc_s, _ = _services(db)
    business = await biz_s.create(user_id=user_id, name="Skyra", niche="Salon")
    location = await loc_s.create(
        user_id=user_id,
        business_id=business.id,
        name="Vashi",
        google_review_url=google_review_url,
    )
    return business, location


async def test_create_campaign_mints_opaque_token_and_url(db_session):
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)

    campaign = await campaign_s.create(
        user_id=user_id,
        location_id=location.id,
        name="Reception QR",
        campaign_type=CampaignType.RECEPTION,
    )

    assert campaign.public_token and str(campaign.id) not in campaign.public_token
    assert campaign_s.public_review_url(campaign) == (
        f"{get_settings().public_base_url.rstrip('/')}/r/{campaign.public_token}"
    )


async def test_effective_google_url_prefers_campaign_override(db_session):
    user_id = uuid.uuid4()
    _, location = await _seed_location(
        db_session, user_id=user_id, google_review_url="https://g.page/loc-default"
    )
    _, _, campaign_s = _services(db_session)

    inherits = await campaign_s.create(user_id=user_id, location_id=location.id, name="A")
    overrides = await campaign_s.create(
        user_id=user_id,
        location_id=location.id,
        name="B",
        google_review_url="https://g.page/campaign-override",
    )

    assert await campaign_s.effective_google_review_url(inherits) == "https://g.page/loc-default"
    assert await campaign_s.effective_google_review_url(overrides) == "https://g.page/campaign-override"


async def test_activate_deactivate_roundtrip(db_session):
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)
    campaign = await campaign_s.create(user_id=user_id, location_id=location.id, name="A")

    assert campaign.is_active is True
    await campaign_s.set_active(user_id=user_id, campaign_id=campaign.id, is_active=False)
    assert (await campaign_s.get(user_id=user_id, campaign_id=campaign.id)).is_active is False
    await campaign_s.set_active(user_id=user_id, campaign_id=campaign.id, is_active=True)
    assert (await campaign_s.get(user_id=user_id, campaign_id=campaign.id)).is_active is True


async def test_settings_defaults_to_empty_dict_when_omitted(db_session):
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)
    campaign = await campaign_s.create(user_id=user_id, location_id=location.id, name="A")
    assert campaign.settings == {}


async def test_settings_round_trips_arbitrary_unvalidated_keys(db_session):
    """GAP-7: `settings` is genuinely opaque — no key is stripped, renamed,
    or reshaped. Whatever shape a caller sends is exactly what comes back."""
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)
    arbitrary = {
        "qr_style": {"fg": "#000", "bg": "#fff", "logo_url": "https://example.com/logo.png"},
        "some_future_field_nobody_has_defined_yet": [1, 2, 3],
        "nested": {"a": {"b": {"c": True}}},
    }
    campaign = await campaign_s.create(
        user_id=user_id, location_id=location.id, name="A", settings=arbitrary
    )
    assert campaign.settings == arbitrary

    fetched = await campaign_s.get(user_id=user_id, campaign_id=campaign.id)
    assert fetched.settings == arbitrary


async def test_settings_update_replaces_the_whole_dict(db_session):
    """Documents actual behavior: `update` REPLACES `settings` wholesale —
    it does not merge with the previous value. A caller that wants to keep
    existing keys must resend them."""
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)
    campaign = await campaign_s.create(
        user_id=user_id, location_id=location.id, name="A", settings={"a": 1, "b": 2}
    )
    updated = await campaign_s.update(
        user_id=user_id, campaign_id=campaign.id, fields={"settings": {"c": 3}}
    )
    assert updated.settings == {"c": 3}  # "a"/"b" are gone, not merged


async def test_settings_over_size_limit_is_rejected_on_create_and_update(db_session):
    user_id = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=user_id)
    _, _, campaign_s = _services(db_session)
    limit = get_settings().campaign_settings_max_bytes
    huge = {"blob": "x" * (limit + 1)}

    with pytest.raises(ValidationException):
        await campaign_s.create(user_id=user_id, location_id=location.id, name="A", settings=huge)

    campaign = await campaign_s.create(user_id=user_id, location_id=location.id, name="B")
    with pytest.raises(ValidationException):
        await campaign_s.update(user_id=user_id, campaign_id=campaign.id, fields={"settings": huge})
    # The rejected update never touched the row.
    assert (await campaign_s.get(user_id=user_id, campaign_id=campaign.id)).settings == {}


async def test_cross_user_cannot_touch_another_users_campaign(db_session):
    owner = uuid.uuid4()
    intruder = uuid.uuid4()
    _, location = await _seed_location(db_session, user_id=owner)
    _, _, campaign_s = _services(db_session)
    campaign = await campaign_s.create(user_id=owner, location_id=location.id, name="A")

    with pytest.raises(NotFoundException):
        await campaign_s.get(user_id=intruder, campaign_id=campaign.id)
    with pytest.raises(NotFoundException):
        await campaign_s.update(user_id=intruder, campaign_id=campaign.id, fields={"name": "hijack"})
    with pytest.raises(NotFoundException):
        await campaign_s.delete(user_id=intruder, campaign_id=campaign.id)
    with pytest.raises(NotFoundException):
        await campaign_s.list(user_id=intruder, location_id=location.id)
