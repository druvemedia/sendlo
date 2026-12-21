"""Task 16: the link from a Sendlo location to a Google location, the QR marker, where a session came from, and the QR
summary. The real app and schema on the rollback `db_session`; gmb-service is a fake transport.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

import app.api.deps as deps
import app.services.qr_summary_service as qr_summary
from app.api.v1.console import campaigns as campaigns_router
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.main import app
from app.models.campaign import Campaign
from app.models.enums import SessionSource
from app.models.location import Location
from app.models.review_session import ReviewSession
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.gmb_client import GmbServiceClient
from app.services.tokens import new_session_token
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests._rc6_helpers import drive_full, seed, set_session_time

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)  # 09:30 in Kolkata
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def api(db_session, monkeypatch):
    """`api.owned` is what the fake gmb-service says belongs to whom; `api.answer` replaces its answer."""
    redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "redis_client", redis)
    monkeypatch.setattr(qr_summary, "utcnow", lambda: NOW)

    class Gmb:
        owned: set[tuple[str, str]] = set()
        answer = None
        requests: list[httpx.Request] = []

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if self.answer is not None:
                return self.answer(request)
            parts = request.url.path.split("/")
            return httpx.Response(200, json={"data": {"owned": (parts[-3], parts[-1]) in self.owned}})

    gmb = Gmb()
    gmb.owned, gmb.requests = set(), []
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[deps.get_gmb_service_client] = (
        lambda: GmbServiceClient(get_settings(), transport=httpx.MockTransport(gmb)))
    limits = (deps.public_landing_rate_limit, deps.session_create_rate_limit, deps.session_read_rate_limit)
    for limit in limits:
        app.dependency_overrides[limit] = lambda: None
    yield gmb
    for dep in (get_db, deps.get_gmb_service_client, *limits):
        app.dependency_overrides.pop(dep, None)


def _auth(user_id) -> dict[str, str]:
    s = get_settings()
    return {"Authorization": "Bearer " + create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm, session_id=str(uuid.uuid4()),
        issuer=s.jwt_issuer, audience=s.jwt_audience)}


async def _call(method, path, user_id=None, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, f"/api/v1{path}", headers=_auth(user_id) if user_id else {}, **kwargs)


async def _link(user_id, location_id, gmb_location_id) -> httpx.Response:
    return await _call("PUT", f"/review/locations/{location_id}/google-location", user_id,
                       json={"gmb_location_id": str(gmb_location_id) if gmb_location_id else None})


async def _stored_link(db, location_id):
    await db.flush()
    db.expire_all()
    return await db.scalar(select(Location.gmb_location_id).where(Location.id == location_id))


async def _summary(user_id, **params) -> dict:
    response = await _call("GET", "/review/analytics/summary", user_id, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _opened(db, campaign, when, *, source=None) -> ReviewSession:
    session = await ReviewSessionRepository(db).create(
        campaign_id=campaign.id, session_token=new_session_token(), expires_at=when + timedelta(hours=24), device=None,
        referrer=None, ip_hash=None, source=source)
    await set_session_time(db, session, when)
    await db.execute(update(ReviewSession).where(ReviewSession.id == session.id).values(rated_at=None))
    return session


async def _seed_old(db, **kwargs):
    """A campaign that has existed since the start of the year."""
    seeded = await seed(db, **kwargs)
    await db.execute(update(Campaign).where(Campaign.id == seeded[2].id).values(created_at=OLD))
    return seeded


# ------------------------------------------------------------------------------------------------ link to Google
async def test_owner_links_and_unlinks_a_google_location(api, db_session):
    _, loc, _, _, owner = await seed(db_session)
    location_id, google = loc.id, uuid.uuid4()
    api.owned.add((str(owner), str(google)))

    linked = await _link(owner, location_id, google)
    assert linked.status_code == 200
    assert linked.json()["data"]["gmb_location_id"] == str(google)
    assert await _stored_link(db_session, location_id) == google
    request = api.requests[0]
    assert request.headers["authorization"] == f"Bearer {get_settings().admin_service_credential}"
    assert request.url.path == f"/api/v1/internal/gmb/users/{owner}/locations/{google}"

    api.answer = lambda r: httpx.Response(500)  # removing a link must not depend on gmb-service
    assert (await _link(owner, location_id, None)).status_code == 200
    assert await _stored_link(db_session, location_id) is None


async def test_someone_elses_google_location_is_refused(api, db_session):
    _, loc, _, _, owner = await seed(db_session)
    google = uuid.uuid4()
    api.owned.add((str(uuid.uuid4()), str(google)))
    assert (await _link(owner, loc.id, google)).status_code == 404
    assert await _stored_link(db_session, loc.id) is None


async def test_someone_elses_sendlo_location_is_refused_without_asking_gmb(api, db_session):
    _, loc, _, _, _ = await seed(db_session)
    stranger, google = uuid.uuid4(), uuid.uuid4()
    api.owned.add((str(stranger), str(google)))
    assert (await _link(stranger, loc.id, google)).status_code == 404
    assert api.requests == [] and await _stored_link(db_session, loc.id) is None


def _timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(500), lambda r: httpx.Response(401), lambda r: httpx.Response(200, text="<html>"),
    lambda r: httpx.Response(200, json={"data": None}), _timeout,
], ids=["500", "401", "not-json", "no-data", "timeout"])
async def test_no_answer_from_gmb_saves_nothing(api, db_session, answer):
    _, loc, _, _, owner = await seed(db_session)
    api.answer = answer
    assert (await _link(owner, loc.id, uuid.uuid4())).status_code == 502
    assert await _stored_link(db_session, loc.id) is None


async def test_only_a_real_true_counts_as_owned(api, db_session):
    _, loc, _, _, owner = await seed(db_session)
    api.answer = lambda r: httpx.Response(200, json={"data": {"owned": "false"}})
    assert (await _link(owner, loc.id, uuid.uuid4())).status_code == 404


async def test_link_needs_a_sign_in_and_a_known_body(api, db_session):
    _, loc, _, _, owner = await seed(db_session)
    path = f"/review/locations/{loc.id}/google-location"
    assert (await _call("PUT", path, json={"gmb_location_id": None})).status_code == 401
    assert (await _call("PUT", path, owner, json={})).status_code == 422
    assert (await _call("PUT", path, owner, json={"gmb_location_id": "x"})).status_code == 422


async def test_the_ordinary_update_cannot_set_the_link(api, db_session):
    _, loc, _, _, owner = await seed(db_session)
    await _call("PATCH", f"/review/locations/{loc.id}", owner, json={"gmb_location_id": str(uuid.uuid4())})
    assert await _stored_link(db_session, loc.id) is None


@pytest.mark.parametrize("url", ["gmb-service:8000", "http://", "ftp://gmb"])
def test_a_wrong_gmb_service_url_stops_the_start(url):
    with pytest.raises(ValueError):
        Settings(GMB_SERVICE_URL=url)


# --------------------------------------------------------------------------------------- QR marker and session source
async def test_qr_contains_the_marker_and_the_shown_link_does_not(api, db_session, monkeypatch):
    _, _, campaign, _, owner = await seed(db_session)
    encoded = []
    monkeypatch.setattr(campaigns_router, "render_qr", lambda url, *, fmt: encoded.append(url) or (b"x", "image/png"))
    response = await _call("GET", f"/review/campaigns/{campaign.id}/qr", owner)
    assert response.status_code == 200
    shown = (await _call("GET", f"/review/campaigns/{campaign.id}", owner)).json()["data"]["public_review_url"]
    assert shown.endswith(f"/r/{campaign.public_token}")
    assert encoded == [shown + "?s=qr"]


@pytest.mark.parametrize(("sent", "stored"), [
    ({}, None), ({"source": None}, None), ({"source": "qr"}, "QR"), ({"source": " QR "}, "QR"), ({"source": "link"}, "LINK"),
    ({"source": "poster"}, None), ({"source": ""}, None),
])
async def test_session_source(api, db_session, sent, stored):
    """Without a marker the source stays unknown: QR codes printed before it exists don't send one."""
    _, _, campaign, _, _ = await seed(db_session)
    response = await _call("POST", f"/r/{campaign.public_token}/session", json=sent)
    assert response.status_code in (200, 201), response.text
    assert await db_session.scalar(select(ReviewSession.source).where(ReviewSession.campaign_id == campaign.id)) == stored


def test_unknown_markers_are_not_guessed():
    assert SessionSource.parse("qr") is SessionSource.QR
    assert SessionSource.parse("qr2") is None and SessionSource.parse(None) is None


# ----------------------------------------------------------------------------------------------------------- summary
async def test_summary_compares_and_splits_by_source(api, db_session):
    _, loc, campaign, services, owner = await _seed_old(db_session)
    for days, source in ((1, "QR"), (2, "QR"), (3, "LINK"), (4, None)):
        await _opened(db_session, campaign, NOW - timedelta(days=days), source=source)
    await _opened(db_session, campaign, NOW - timedelta(days=9))
    await _opened(db_session, campaign, NOW - timedelta(days=10))
    done = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="redirected")
    await set_session_time(db_session, done, NOW - timedelta(days=2))

    data = await _summary(owner, period="last_7_days")
    opens = data["metrics"]["opens"]
    assert (opens["current"], opens["previous"], opens["change_pct"], opens["source"]) == (5, 2, 150.0, "sendlo")
    assert sum(p["value"] for p in opens["trend"]) == 5 and len(opens["trend"]) == len(opens["compared_trend"]) == 7
    assert data["metrics"]["ratings_given"]["current"] == 1
    assert data["metrics"]["reviews_generated"]["current"] == 1
    assert data["metrics"]["continued_to_google"]["current"] == 1
    assert data["metrics"]["continue_rate"]["current"] == 20
    assert data["sources"] == {"qr": 2, "link": 1, "not_recorded": 2}
    row, = data["campaigns"]
    assert (row["opens"], row["previous_opens"], row["continued_to_google"], row["continue_rate"]) == (5, 2, 1, 20.0)
    assert row["location_id"] == str(loc.id) and row["gmb_location_id"] is None
    assert data["google_posting_known"] is False


async def test_a_day_begins_in_the_owners_time_zone(api, db_session):
    _, _, campaign, _, owner = await _seed_old(db_session)
    await _opened(db_session, campaign, datetime(2026, 12, 20, 18, 45, tzinfo=timezone.utc))  # 00:15 on the 21st in India
    india = await _summary(owner, period="today")
    assert india["metrics"]["opens"]["current"] == 1
    assert india["metrics"]["opens"]["trend"] == [{"date": "2026-12-21", "value": 1}]
    assert (await _summary(owner, period="today", time_zone="UTC"))["metrics"]["opens"]["current"] == 0


async def test_today_is_compared_with_yesterday_up_to_the_same_time(api, db_session):
    _, _, campaign, _, owner = await _seed_old(db_session)
    await _opened(db_session, campaign, NOW - timedelta(hours=25))
    await _opened(db_session, campaign, NOW - timedelta(hours=23))
    opens = (await _summary(owner, period="today"))["metrics"]["opens"]
    assert (opens["previous"], opens["note"]) == (1, "same_time_yesterday")


async def test_no_campaign_is_not_a_zero(api, db_session):
    data = await _summary(uuid.uuid4())
    assert data["metrics"]["opens"]["state"] == "not_connected" and data["metrics"]["opens"]["current"] is None
    assert data["sources"] is None and data["campaigns"] == [] and data["top_campaign"] is None


async def test_a_new_campaign_has_no_history(api, db_session):
    _, _, campaign, _, owner = await seed(db_session)
    await db_session.execute(update(Campaign).values(created_at=NOW - timedelta(days=2)).where(Campaign.id == campaign.id))
    await _opened(db_session, campaign, NOW - timedelta(days=1))
    data = await _summary(owner, period="last_7_days")
    opens = data["metrics"]["opens"]
    assert (opens["current"], opens["previous"], opens["change_state"]) == (1, None, "not_enough_history")
    assert data["campaigns"][0]["previous_opens"] is None
    assert data["metrics"]["continue_rate"]["current"] == 0


async def test_nothing_opened_is_zero_but_has_no_rate(api, db_session):
    _, _, _, _, owner = await _seed_old(db_session)
    metrics = (await _summary(owner, period="last_7_days"))["metrics"]
    assert (metrics["opens"]["current"], metrics["opens"]["change_state"]) == (0, "no_change")
    assert metrics["continue_rate"]["current"] is None


async def test_owners_never_see_each_other_and_all_businesses_count(api, db_session):
    _, loc_a, first, _, owner = await _seed_old(db_session)
    _, _, second, _, _ = await _seed_old(db_session, user_id=owner)
    _, loc_x, foreign, _, stranger = await _seed_old(db_session)
    google = uuid.uuid4()
    # The same Google location recorded on both sides, as after a change of owner: still no way across.
    await db_session.execute(update(Location).where(Location.id.in_([loc_a.id, loc_x.id])).values(gmb_location_id=google))
    for campaign, times in ((first, 1), (second, 2), (foreign, 5)):
        for _ in range(times):
            await _opened(db_session, campaign, NOW - timedelta(days=1))
    data = await _summary(owner)
    assert data["metrics"]["opens"]["current"] == 3
    assert [c["campaign_id"] for c in data["campaigns"]] == [str(second.id), str(first.id)]
    linked = await _summary(owner, gmb_location_id=str(google))
    assert linked["metrics"]["opens"]["current"] == 1 and linked["campaigns"][0]["gmb_location_id"] == str(google)
    assert (await _summary(stranger))["metrics"]["opens"]["current"] == 5
    assert (await _summary(owner, gmb_location_id=str(uuid.uuid4())))["metrics"]["opens"]["state"] == "not_connected"


async def test_top_campaign_needs_enough_opens_and_a_clear_lead(api, db_session):
    _, _, first, _, owner = await _seed_old(db_session)
    _, _, second, _, _ = await _seed_old(db_session, user_id=owner)
    for _ in range(9):
        await _opened(db_session, first, NOW - timedelta(days=1))
    assert (await _summary(owner))["top_campaign"] is None
    await _opened(db_session, first, NOW - timedelta(days=1))
    assert (await _summary(owner))["top_campaign"]["opens"] == 10
    for _ in range(10):
        await _opened(db_session, second, NOW - timedelta(days=1))
    assert (await _summary(owner))["top_campaign"] is None


@pytest.mark.parametrize("params", [
    {"period": "forever"}, {"period": "custom"}, {"compare": "week"}, {"time_zone": "Mars/Base"},
    {"time_zone": "../../etc/passwd"}, {"period": "custom", "date_from": "2026-12-20", "date_to": "2026-12-01"},
    {"period": "custom", "date_from": "2026-12-20", "date_to": "2027-01-01"}, {"gmb_location_id": "x"},
])
async def test_wrong_parameters(api, db_session, params):
    assert (await _call("GET", "/review/analytics/summary", uuid.uuid4(), params=params)).status_code == 422


async def test_summary_needs_a_sign_in(api):
    assert (await _call("GET", "/review/analytics/summary")).status_code == 401
