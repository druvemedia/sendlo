"""Service-layer tests for `BusinessContextService` — the versioned,
two-provenance-layer business context.

Covers: a new version becomes the single active version for its source;
the owner and super-admin layers are independent; the console cannot touch
the super-admin layer; reverting is an `activate` call; ownership scoping.
"""

import uuid

import pytest

from app.models.enums import ContextSource
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.services.business_context_service import BusinessContextService
from app.services.business_service import BusinessService
from sendlo_shared.exceptions import ForbiddenException, NotFoundException

pytestmark = pytest.mark.asyncio


def _ctx_service(db):
    return BusinessContextService(
        business_repo=BusinessRepository(db), context_repo=BusinessContextRepository(db)
    )


async def _business(db, user_id):
    return await BusinessService(business_repo=BusinessRepository(db)).create(
        user_id=user_id, name="Skyra"
    )


async def test_new_owner_version_is_the_single_active_one(db_session):
    user_id = uuid.uuid4()
    business = await _business(db_session, user_id)
    svc = _ctx_service(db_session)

    v1 = await svc.create_owner_version(
        user_id=user_id, business_id=business.id, content={"brand_tone": "warm"}
    )
    v2 = await svc.create_owner_version(
        user_id=user_id, business_id=business.id, content={"brand_tone": "crisp"}
    )

    assert (v1.version, v2.version) == (1, 2)
    versions, active = await svc.get_for_owner(user_id=user_id, business_id=business.id)
    assert active[ContextSource.BUSINESS_OWNER].id == v2.id
    assert active[ContextSource.BUSINESS_OWNER].brand_tone == "crisp"
    assert sum(1 for v in versions if v.source is ContextSource.BUSINESS_OWNER and v.is_active) == 1


async def test_owner_and_super_admin_layers_are_independent(db_session):
    user_id = uuid.uuid4()
    business = await _business(db_session, user_id)
    svc = _ctx_service(db_session)

    await svc.create_owner_version(
        user_id=user_id, business_id=business.id, content={"brand_tone": "owner-tone"}
    )
    admin_v = await svc.upsert_admin_version(
        business_id=business.id, admin_id="admin-42", content={"brand_tone": "admin-tone"}
    )

    _, active = await svc.get_for_owner(user_id=user_id, business_id=business.id)
    assert active[ContextSource.BUSINESS_OWNER].brand_tone == "owner-tone"
    assert active[ContextSource.SUPER_ADMIN].brand_tone == "admin-tone"
    assert active[ContextSource.SUPER_ADMIN].id == admin_v.id
    assert active[ContextSource.SUPER_ADMIN].created_by_admin_id == "admin-42"


async def test_console_cannot_activate_a_super_admin_version(db_session):
    user_id = uuid.uuid4()
    business = await _business(db_session, user_id)
    svc = _ctx_service(db_session)
    admin_v = await svc.upsert_admin_version(
        business_id=business.id, admin_id="admin-1", content={"brand_tone": "x"}
    )

    with pytest.raises(ForbiddenException):
        await svc.activate_owner_version(
            user_id=user_id, business_id=business.id, version_id=admin_v.id
        )


async def test_activate_reverts_to_an_older_owner_version(db_session):
    user_id = uuid.uuid4()
    business = await _business(db_session, user_id)
    svc = _ctx_service(db_session)

    v1 = await svc.create_owner_version(
        user_id=user_id, business_id=business.id, content={"brand_tone": "v1"}
    )
    await svc.create_owner_version(
        user_id=user_id, business_id=business.id, content={"brand_tone": "v2"}
    )

    reverted = await svc.activate_owner_version(
        user_id=user_id, business_id=business.id, version_id=v1.id
    )
    assert reverted.is_active is True
    _, active = await svc.get_for_owner(user_id=user_id, business_id=business.id)
    assert active[ContextSource.BUSINESS_OWNER].id == v1.id


async def test_context_is_scoped_to_the_owning_user(db_session):
    owner = uuid.uuid4()
    intruder = uuid.uuid4()
    business = await _business(db_session, owner)
    svc = _ctx_service(db_session)

    with pytest.raises(NotFoundException):
        await svc.get_for_owner(user_id=intruder, business_id=business.id)
    with pytest.raises(NotFoundException):
        await svc.create_owner_version(
            user_id=intruder, business_id=business.id, content={"brand_tone": "nope"}
        )
