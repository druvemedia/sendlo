"""Service-layer tests for `BusinessServiceOfferingService` — the creator
console's catalog-service adopt list."""

import uuid

import pytest

from app.repositories.business_repository import BusinessRepository
from app.repositories.business_service_repository import BusinessServiceRepository
from app.repositories.catalog_repository import CatalogRepository
from app.services.business_service import BusinessService
from app.services.business_service_offering_service import BusinessServiceOfferingService
from sendlo_shared.exceptions import ConflictException, NotFoundException
from tests._rc2_helpers import seed_beauty_salon

pytestmark = pytest.mark.asyncio


def _svc(db):
    return BusinessServiceOfferingService(
        business_repo=BusinessRepository(db),
        catalog_repo=CatalogRepository(db),
        offering_repo=BusinessServiceRepository(db),
    )


async def _business(db, *, user_id, niche_id=None):
    return await BusinessService(
        business_repo=BusinessRepository(db), catalog_repo=CatalogRepository(db)
    ).create(user_id=user_id, name="Skyra", niche_id=niche_id)


async def test_list_shows_catalog_for_niche_with_enabled_flags(db_session):
    user_id = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    business = await _business(db_session, user_id=user_id, niche_id=niche.id)
    svc = _svc(db_session)

    niche_id, offered = await svc.list_for_console(user_id=user_id, business_id=business.id)
    assert niche_id == niche.id
    assert {o.service.slug for o in offered} == {"haircut", "hair-colour", "nails"}
    assert all(o.is_enabled is False for o in offered)

    _, offered = await svc.set_enabled(
        user_id=user_id,
        business_id=business.id,
        enabled_service_ids=[services["haircut"].id, services["nails"].id],
    )
    enabled = {o.service.slug for o in offered if o.is_enabled}
    assert enabled == {"haircut", "nails"}

    # Toggling again drops one.
    _, offered = await svc.set_enabled(
        user_id=user_id, business_id=business.id, enabled_service_ids=[services["haircut"].id]
    )
    assert {o.service.slug for o in offered if o.is_enabled} == {"haircut"}


async def test_no_niche_means_empty_list_and_set_is_conflict(db_session):
    user_id = uuid.uuid4()
    await seed_beauty_salon(db_session)
    business = await _business(db_session, user_id=user_id, niche_id=None)
    svc = _svc(db_session)

    niche_id, offered = await svc.list_for_console(user_id=user_id, business_id=business.id)
    assert niche_id is None and offered == []

    with pytest.raises(ConflictException):
        await svc.set_enabled(user_id=user_id, business_id=business.id, enabled_service_ids=[])


async def test_cannot_enable_a_service_from_another_niche(db_session):
    user_id = uuid.uuid4()
    niche, _ = await seed_beauty_salon(db_session)
    # A service under a different niche.
    other = await CatalogService_upsert_other(db_session)
    business = await _business(db_session, user_id=user_id, niche_id=niche.id)
    with pytest.raises(NotFoundException):
        await _svc(db_session).set_enabled(
            user_id=user_id, business_id=business.id, enabled_service_ids=[other]
        )


async def test_ownership_isolation(db_session):
    owner = uuid.uuid4()
    intruder = uuid.uuid4()
    niche, services = await seed_beauty_salon(db_session)
    business = await _business(db_session, user_id=owner, niche_id=niche.id)
    svc = _svc(db_session)
    with pytest.raises(NotFoundException):
        await svc.list_for_console(user_id=intruder, business_id=business.id)
    with pytest.raises(NotFoundException):
        await svc.set_enabled(
            user_id=intruder, business_id=business.id, enabled_service_ids=[services["haircut"].id]
        )


async def CatalogService_upsert_other(db) -> uuid.UUID:
    from app.services.catalog_service import CatalogService

    await CatalogService(catalog_repo=CatalogRepository(db)).upsert_catalog(
        niche={"slug": "restaurant", "name": "Restaurant"},
        services=[
            {
                "slug": "dining",
                "name": "Dining",
                "question_set": {
                    "name": "Dining",
                    "questions": [{"kind": "TEXT", "prompt": "How was it?"}],
                },
            }
        ],
    )
    svc = await CatalogRepository(db).get_service_by_slug(
        niche_id=(await CatalogRepository(db).get_niche_by_slug("restaurant")).id, slug="dining"
    )
    return svc.id
