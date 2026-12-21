"""Task 16: the internal question review-service asks before it links a location."""

import uuid

import httpx
import pytest
from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.models.gmb_location import GmbLocation
from tests.series_test_utils import seed_location

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ask(db_session):
    app.dependency_overrides[get_db] = lambda: db_session

    async def _ask(user_id, location_id, credential=get_settings().admin_service_credential):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(f"/api/v1/internal/gmb/users/{user_id}/locations/{location_id}",
                                    headers={"Authorization": f"Bearer {credential}"} if credential else {})

    yield _ask
    app.dependency_overrides.pop(get_db)


async def test_only_the_owner_of_an_enabled_location(ask, db_session):
    mine, other = await seed_location(db_session), await seed_location(db_session)
    assert (await ask(mine.owner_id, mine.location_id)).json()["data"] == {"owned": True}
    for user, location in ((mine.owner_id, other.location_id), (mine.owner_id, uuid.uuid4()), (uuid.uuid4(), mine.location_id)):
        assert (await ask(user, location)).json()["data"] == {"owned": False}
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == mine.location_id).values(enabled=False))
    db_session.expire_all()
    assert (await ask(mine.owner_id, mine.location_id)).json()["data"] == {"owned": False}


@pytest.mark.parametrize("credential", [None, "", "wrong"])
async def test_needs_the_service_credential(ask, credential):
    assert (await ask(uuid.uuid4(), uuid.uuid4(), credential)).status_code == 401
