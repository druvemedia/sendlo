"""Shared RC-2 test seeding helpers (rollback `db_session` scope)."""

import uuid
from datetime import timedelta

from app.core.config import get_settings
from app.models.enums import ReviewRoute
from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.scripts.seed_questionnaire import BEAUTY_SALON
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.catalog_service import CatalogService
from app.services.location_service import LocationService
from app.services.tokens import new_session_token
from sendlo_shared.utils import utcnow


async def seed_beauty_salon(db):
    """Seeds the Beauty Salon niche + Haircut / Hair Colour / Nails, each
    with a distinct published questionnaire. Returns (niche, {slug: service})."""
    await CatalogService(catalog_repo=CatalogRepository(db)).upsert_catalog(
        niche=BEAUTY_SALON["niche"], services=BEAUTY_SALON["services"]
    )
    repo = CatalogRepository(db)
    niche = await repo.get_niche_by_slug("beauty-salon")
    services = {
        svc["slug"]: await repo.get_service_by_slug(niche_id=niche.id, slug=svc["slug"])
        for svc in BEAUTY_SALON["services"]
    }
    return niche, services


async def seed_business_ready(db, *, niche_id, enabled_service_ids, user_id=None):
    """Business (niche set) + location + active campaign + business_services
    enabled for the given service ids. Returns (business, location, campaign)."""
    user_id = user_id or uuid.uuid4()
    biz = await BusinessService(
        business_repo=BusinessRepository(db), catalog_repo=CatalogRepository(db)
    ).create(user_id=user_id, name="Skyra", niche_id=niche_id)
    location = await LocationService(
        business_repo=BusinessRepository(db), location_repo=LocationRepository(db)
    ).create(
        user_id=user_id, business_id=biz.id, name="Vashi", google_review_url="https://g.page/skyra"
    )
    campaign = await CampaignService(
        settings=get_settings(),
        business_repo=BusinessRepository(db),
        location_repo=LocationRepository(db),
        campaign_repo=CampaignRepository(db),
    ).create(user_id=user_id, location_id=location.id, name="Reception QR")

    offerings = BusinessServiceRepository(db)
    for pos, sid in enumerate(enabled_service_ids):
        await offerings.add(business_id=biz.id, service_id=sid, is_enabled=True, position=pos)
    return biz, location, campaign


async def seed_google_session(db, campaign, *, rating=5):
    """A review session already rated (route decided by `rating`)."""
    repo = ReviewSessionRepository(db)
    session = await repo.create(
        campaign_id=campaign.id,
        session_token=new_session_token(),
        expires_at=utcnow() + timedelta(hours=24),
        device=None,
        referrer=None,
        ip_hash=None,
    )
    route = ReviewRoute.GOOGLE if rating >= 4 else ReviewRoute.PRIVATE
    await repo.apply_rating(session, rating=rating, route=route, rated_at=utcnow())
    return session
