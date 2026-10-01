"""GMB-11G HTTP tests: the owner service catalog — merged view, create (one or a
pasted list), update, delete, duplicate/limit rules, ownership — against the real
app + real Postgres/Redis (same posture as `test_gmb_post_series_api`)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

import app.api.deps as deps
from app.api.v1.owner_services import owner_services_write_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_location import GmbLocation
from app.models.gmb_owner_service import GmbOwnerService
from app.repositories.gmb_location_repository import GmbLocationRepository
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_post_publish_api import _auth_header, _seed_enabled_location

API = "/api/v1/gmb"


def _client_with_google_services(*names: str) -> FakeGoogleBusinessProfileClient:
    profile = {
        "name": "locations/67890",
        "title": "Skyra Salon",
        "storefrontAddress": {"addressLines": ["1 Main St"], "locality": "Metropolis"},
        "categories": {"primaryCategory": {"name": "categories/gcid:beauty_salon", "displayName": "Beauty Parlour"}},
        "openInfo": {"status": "OPEN"},
        "serviceItems": [
            {"freeFormServiceItem": {"category": "categories/gcid:beauty_salon", "label": {"displayName": n}}}
            for n in names
        ],
    }
    return FakeGoogleBusinessProfileClient(profile_by_resource={"locations/67890": profile})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(deps, "google_client", FakeGoogleBusinessProfileClient())
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[owner_services_write_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(owner_services_write_rate_limit, None)

    async def _cleanup():
        async with database.session_scope() as session:
            await session.execute(text("delete from gmb.gmb_owner_services"))
        await database.dispose()

    asyncio.run(_cleanup())


def _seed(owner, *google_names):
    return _seed_enabled_location(owner, _client_with_google_services(*google_names))["location_id"]


def _add(client, owner, location_id, *items):
    body = {"items": [i if isinstance(i, dict) else {"name": i} for i in items]}
    return client.post(f"{API}/locations/{location_id}/owner-services", json=body, headers=_auth_header(owner))


def _view(client, owner, location_id):
    return client.get(f"{API}/locations/{location_id}/services", headers=_auth_header(owner))


def _owner_rows(location_id) -> list[GmbOwnerService]:
    async def _q():
        async with database.session_scope() as session:
            rows = list(await session.scalars(
                select(GmbOwnerService).where(GmbOwnerService.gmb_location_id == uuid.UUID(location_id))
            ))
        await database.dispose()
        return rows
    return asyncio.run(_q())


# ---------------------------------------------------------------------- auth
def test_endpoints_require_authentication():
    with TestClient(app) as client:
        assert client.get(f"{API}/locations/{uuid.uuid4()}/services").status_code == 401
        assert client.post(f"{API}/locations/{uuid.uuid4()}/owner-services", json={"items": [{"name": "x"}]}).status_code == 401
        assert client.patch(f"{API}/owner-services/{uuid.uuid4()}", json={"active": False}).status_code == 401
        assert client.delete(f"{API}/owner-services/{uuid.uuid4()}").status_code == 401


# ------------------------------------------------------------- merged view
def test_merged_view_shows_google_owner_and_both_with_auto_count():
    owner = uuid.uuid4()
    loc = _seed(owner, "Hair Coloring", "Haircut")
    with TestClient(app) as client:
        assert _add(client, owner, loc, {"name": "hair coloring", "description": "Root touch-ups"}, "Facial").status_code == 200

        resp = _view(client, owner, loc)
        assert resp.status_code == 200
        data = resp.json()["data"]
        by_name = {e["name"].casefold(): e for e in data["items"]}
        assert by_name["hair coloring"]["source"] == "BOTH"  # one logical service, Google's label kept
        assert by_name["hair coloring"]["name"] == "Hair Coloring"
        assert by_name["hair coloring"]["description"] == "Root touch-ups"  # owner description preferred
        assert by_name["hair coloring"]["owner_service"]["name"] == "hair coloring"
        assert by_name["haircut"]["source"] == "GOOGLE" and by_name["haircut"]["owner_service"] is None
        assert by_name["facial"]["source"] == "OWNER" and by_name["facial"]["eligible_for_auto"] is True
        assert data["eligible_for_auto_count"] == 3  # Hair Coloring (once), Haircut, Facial
        assert data["owner_services_count"] == 2
        assert data["owner_services_limit"] == get_settings().gmb_owner_services_max_per_location


def test_spelling_variants_stay_distinct():
    owner = uuid.uuid4()
    loc = _seed(owner, "Hair Coloring")
    with TestClient(app) as client:
        _add(client, owner, loc, "Hair Colour")
        sources = {e["name"]: e["source"] for e in _view(client, owner, loc).json()["data"]["items"]}
        assert sources == {"Hair Coloring": "GOOGLE", "Hair Colour": "OWNER"}


def test_inactive_owner_service_is_listed_but_not_eligible():
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        created = _add(client, owner, loc, "Facial").json()["data"]["created"][0]
        client.patch(f"{API}/owner-services/{created['id']}", json={"active": False}, headers=_auth_header(owner))
        data = _view(client, owner, loc).json()["data"]
        assert data["items"][0]["eligible_for_auto"] is False
        assert data["eligible_for_auto_count"] == 0


# ------------------------------------------------------------------ create
def test_bulk_create_normalises_and_skips_duplicates_without_failing():
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        _add(client, owner, loc, "Manicure")
        resp = _add(client, owner, loc, "  Hair   Coloring ", "Hair Spa", "hair coloring", "MANICURE", "Pedicure")

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert [c["name"] for c in data["created"]] == ["Hair Coloring", "Hair Spa", "Pedicure"]
        assert data["skipped"] == [
            {"name": "hair coloring", "reason": "DUPLICATE"},  # in-batch, case-insensitive
            {"name": "MANICURE", "reason": "DUPLICATE"},  # already saved
        ]
    assert sorted(r.name for r in _owner_rows(loc)) == ["Hair Coloring", "Hair Spa", "Manicure", "Pedicure"]


@pytest.mark.parametrize(
    "items",
    [
        pytest.param([{"name": f"Service {i}"} for i in range(51)], id="51-items"),
        pytest.param([{"name": "Ok"}, {"name": "   "}], id="blank-name"),
        pytest.param([{"name": "Ok"}, {"name": "x" * 256}], id="name-too-long"),
        pytest.param([{"name": "Ok"}, {"name": "Facial", "description": "y" * 301}], id="description-too-long"),
        pytest.param([], id="empty-list"),
    ],
)
def test_invalid_requests_are_rejected_and_create_nothing(items):
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        resp = client.post(f"{API}/locations/{loc}/owner-services", json={"items": items}, headers=_auth_header(owner))
        assert resp.status_code == 422
    assert _owner_rows(loc) == []


def test_body_cannot_name_a_location():
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        body = {"items": [{"name": "Facial"}], "gmb_location_id": str(uuid.uuid4())}
        assert client.post(f"{API}/locations/{loc}/owner-services", json=body, headers=_auth_header(owner)).status_code == 422


def test_per_location_cap_rejects_the_whole_request(monkeypatch):
    monkeypatch.setattr(deps, "settings", get_settings().model_copy(update={"gmb_owner_services_max_per_location": 3}))
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        assert _add(client, owner, loc, "A1", "B1").status_code == 200
        resp = _add(client, owner, loc, "C1", "D1")
        assert resp.status_code == 422
        names = sorted(e["name"] for e in _view(client, owner, loc).json()["data"]["items"])
        assert names == ["A1", "B1"]  # all-or-nothing
        assert _add(client, owner, loc, "C1", "a1").status_code == 200  # a skipped duplicate does not count


# -------------------------------------------------------- update / delete
def test_update_rename_describe_toggle_and_delete():
    owner = uuid.uuid4()
    loc = _seed(owner)
    with TestClient(app) as client:
        created = _add(client, owner, loc, "Facial", "Manicure").json()["data"]["created"]
        facial = created[0]["id"]
        h = _auth_header(owner)

        resp = client.patch(f"{API}/owner-services/{facial}", json={"name": " Deep  Facial ", "description": "60 minutes"}, headers=h)
        assert resp.status_code == 200
        assert (resp.json()["data"]["name"], resp.json()["data"]["description"]) == ("Deep Facial", "60 minutes")
        assert client.patch(f"{API}/owner-services/{facial}", json={"description": None}, headers=h).json()["data"]["description"] is None
        assert client.patch(f"{API}/owner-services/{facial}", json={"active": False}, headers=h).json()["data"]["active"] is False
        assert client.patch(f"{API}/owner-services/{facial}", json={"name": "deep FACIAL"}, headers=h).status_code == 200  # own case change
        assert client.patch(f"{API}/owner-services/{facial}", json={"name": "MANICURE"}, headers=h).status_code == 409
        assert client.patch(f"{API}/owner-services/{facial}", json={"name": None}, headers=h).status_code == 422
        assert client.patch(f"{API}/owner-services/{facial}", json={"unknown": 1}, headers=h).status_code == 422

        assert client.delete(f"{API}/owner-services/{facial}", headers=h).status_code == 200
        assert [e["name"] for e in _view(client, owner, loc).json()["data"]["items"]] == ["Manicure"]
        assert client.delete(f"{API}/owner-services/{facial}", headers=h).status_code == 404


# --------------------------------------------------------------- security
def test_another_users_location_and_rows_are_not_found():
    owner, stranger = uuid.uuid4(), uuid.uuid4()
    loc = _seed(owner)
    _seed(stranger)
    with TestClient(app) as client:
        row = _add(client, owner, loc, "Facial").json()["data"]["created"][0]["id"]
        hs = _auth_header(stranger)

        assert _view(client, stranger, loc).status_code == 404
        assert _add(client, stranger, loc, "Intrusion").status_code == 404
        assert client.patch(f"{API}/owner-services/{row}", json={"name": "Hacked"}, headers=hs).status_code == 404
        assert client.delete(f"{API}/owner-services/{row}", headers=hs).status_code == 404
    assert [(r.name, r.active) for r in _owner_rows(loc)] == [("Facial", True)]  # untouched


# ---------------------------------------------- Google sync / retention
def test_owner_services_survive_google_resync_and_content_retention():
    owner = uuid.uuid4()
    loc = _seed(owner, "Haircut")
    with TestClient(app) as client:
        _add(client, owner, loc, {"name": "Facial", "description": "Gentle cleanse"})

    async def _resync_then_expire():
        async with database.session_scope() as session:
            repo = GmbLocationRepository(session)
            location = await session.get(GmbLocation, uuid.UUID(loc))
            now = utcnow()
            await repo.save_profile_sync_success(  # Google now reports no services
                location, display_name=location.display_name, address=location.address,
                phone_number=None, website_uri=None, primary_category_name="Beauty Parlour",
                regular_hours=None, business_status=None, place_id=None, service_items=[],
                synced_at=now, content_expires_at=now - timedelta(seconds=1),
            )
            await repo._apply_content_expiry(location, now=now)  # the 30-day retention wipe
            assert location.service_items is None
        await database.dispose()

    asyncio.run(_resync_then_expire())
    with TestClient(app) as client:
        data = _view(client, owner, loc).json()["data"]
        assert [(e["name"], e["source"], e["description"]) for e in data["items"]] == [("Facial", "OWNER", "Gentle cleanse")]
        assert data["eligible_for_auto_count"] == 1
