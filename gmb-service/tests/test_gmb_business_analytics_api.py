"""Task 16: `/gmb/analytics/*` over HTTP — contract, comparison, missing data, several locations, tenant isolation, and
the insight thresholds. The real app and schema on the rollback `db_session`, with a fixed clock.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import update

import app.api.v1.analytics as analytics_router
import app.services.analytics.service as analytics_service
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.models.automation_settings import GmbAutomationSettings
from app.models.business_context import GmbBusinessContext
from app.models.enums import GmbPostGenerationStatus, GmbPostType, GmbReplyGenerationStatus, ReviewSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_performance import GmbPerformanceSync
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_reply_generation_attempt import GmbReplyGenerationAttempt
from app.models.gmb_review import GmbReview
from app.repositories.gmb_performance_repository import GmbPerformanceRepository, KeywordValue
from app.services.analytics import insights as rules
from app.services.analytics.insights import build_insights
from app.services.audit.collector import PERFORMANCE_METRICS
from sendlo_shared.comparison import metric_block, resolve_comparison
from sendlo_shared.security import create_access_token
from tests.series_test_utils import SeededLocation, seed_location

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)  # 09:30 in Kolkata
THROUGH = date(2026, 12, 18)
MENU = "BUSINESS_FOOD_MENU_CLICKS"
SECTIONS = ("performance", "keywords", "reviews", "posts", "automation", "insights")


@pytest.fixture
def api(db_session, monkeypatch):
    settings = get_settings().model_copy(update={"gmb_analytics_enabled": True})
    monkeypatch.setattr(analytics_service, "utcnow", lambda: NOW)
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[analytics_router._rate_limit] = lambda: None
    app.dependency_overrides[analytics_router.get_analytics_service] = (
        lambda: analytics_service.BusinessAnalyticsService(session=db_session, settings=settings))
    yield settings
    for dep in (get_db, analytics_router._rate_limit, analytics_router.get_analytics_service):
        app.dependency_overrides.pop(dep, None)


def _auth(user_id) -> dict[str, str]:
    s = get_settings()
    return {"Authorization": "Bearer " + create_access_token(
        subject=str(user_id), secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm, session_id=str(uuid.uuid4()),
        issuer=s.jwt_issuer, audience=s.jwt_audience)}


async def _raw(user_id, path, **params) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/api/v1/gmb/analytics/{path}", params=params, headers=_auth(user_id))


async def _get(user_id, path, **params) -> dict:
    response = await _raw(user_id, path, **params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    return body["data"]


async def _location(db, *, owner=None, name="Branch 1", zone=None, connected=True) -> SeededLocation:
    """A location with a finished review sync; `owner` puts it under the same user as another one."""
    seeded = await seed_location(db, connected=connected)
    if owner is not None:
        await db.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(user_id=owner))
        seeded.owner_id = owner
    await db.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(
        display_name=name, google_content_expires_at=NOW + timedelta(days=20), last_review_sync_at=NOW,
        review_sync_status=ReviewSyncStatus.OK))
    if zone:
        db.add(GmbBusinessContext(gmb_location_id=seeded.location_id, time_zone=zone))
    await db.flush()
    db.expire_all()
    return seeded


def _span(first: date, last: date, value: int | None) -> dict[date, int | None]:
    return {first + timedelta(days=i): value for i in range((last - first).days + 1)}


async def _performance(db, seeded, *, through=THROUGH, per_day=None, days=400, skip=(), status="OK", at=None, extra=None):
    """`per_day`: value per metric for every day; every core metric is there, as Google returns them."""
    per_day = {m: 0 for m in PERFORMANCE_METRICS} | {"BUSINESS_BOOKINGS": None, MENU: None} | (per_day or {})
    values = {m: _span(through - timedelta(days=days - 1), through, v) for m, v in per_day.items()}
    for metric, overrides in (extra or {}).items():
        values[metric] |= overrides
    for by_day in values.values():
        for day in skip:
            by_day.pop(day, None)
    at = at or NOW - timedelta(hours=3)
    await GmbPerformanceRepository(db).replace_daily(
        seeded.location_id, metrics=values, values=values, fetched_at=at, expires_at=at + timedelta(days=29))
    db.add(GmbPerformanceSync(gmb_location_id=seeded.location_id, status=status, data_through=through, last_success_at=at))
    await db.flush()


def _review(seeded, created: datetime, *, rating=5, replied_after: timedelta | None = None, seen=NOW, updated=None):
    return GmbReview(
        gmb_location_id=seeded.location_id, google_review_id=uuid.uuid4().hex, google_review_resource="r",
        star_rating=rating, google_create_time=created, google_update_time=updated or created,
        google_reply_comment="Thanks" if replied_after is not None else None,
        google_reply_update_time=created + replied_after if replied_after is not None else None,
        last_synced_at=seen, content_retention_expires_at=NOW + timedelta(days=30), review_media_items=[])


async def _totals(db, seeded, total, average):
    await db.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(
        google_review_total=total, google_review_average=average, google_review_totals_at=NOW))
    db.expire_all()


# -------------------------------------------------------------------------------------------- contract and Google data
async def test_month_to_date_block(db_session, api):
    seeded = await _location(db_session)
    december = _span(date(2026, 12, 1), THROUGH, 0) | {date(2026, 12, 2): 84}
    november = _span(date(2026, 11, 1), date(2026, 11, 30), 0) | {date(2026, 11, 3): 70, date(2026, 11, 25): 500}
    await _performance(db_session, seeded, extra={"CALL_CLICKS": december | november})
    data = await _get(seeded.owner_id, "performance", period="this_month")
    block = data["metrics"]["call_clicks"]
    trend, compared = block.pop("trend"), block.pop("compared_trend")
    assert block == {
        "metric": "call_clicks", "source": "google", "unit": "count", "state": "ok",
        "current": 84, "previous": 70, "difference": 14, "change_pct": 20.0, "change_state": "up",
        "period": {"from": "2026-12-01", "to": "2026-12-18", "partial": True},
        "compared": {"from": "2026-11-01", "to": "2026-11-18", "partial": False},  # 25 November is not in it
        "note": "month_to_date", "data_through": "2026-12-18", "synced_at": "2026-12-21T01:00:00Z",
    }
    assert len(trend) == len(compared) == 18
    assert trend[:2] == [{"date": "2026-12-01", "value": 0}, {"date": "2026-12-02", "value": 84}]
    assert data["coverage"] == {"included": 1, "total": 1, "missing": []} and data["notes"] == []


async def test_google_figures_add_up_only_google_metrics(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={
        "BUSINESS_IMPRESSIONS_DESKTOP_MAPS": 1, "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH": 2,
        "BUSINESS_IMPRESSIONS_MOBILE_MAPS": 3, "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": 4,
        "CALL_CLICKS": 1, "BUSINESS_DIRECTION_REQUESTS": 2, "WEBSITE_CLICKS": 3})
    m = (await _get(seeded.owner_id, "performance", period="yesterday"))["metrics"]
    assert {k: m[k]["current"] for k in m if k not in ("bookings", "menu_clicks", "message_clicks")} == {
        "impressions": 10, "impressions_search": 6, "impressions_maps": 4, "impressions_mobile": 7,
        "impressions_desktop": 3, "customer_actions": 6, "call_clicks": 1, "direction_requests": 2, "website_clicks": 3}
    assert m["impressions"]["period"] == {"from": "2026-12-18", "to": "2026-12-18", "partial": True}
    assert m["impressions"]["note"] == "latest_available_day"
    assert {b["source"] for b in m.values()} == {"google"}


async def test_a_metric_google_never_reports_is_not_zero(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, extra={MENU: {date(2026, 2, 1): 3}})
    m = (await _get(seeded.owner_id, "performance", period="last_7_days"))["metrics"]
    for metric in ("bookings", "message_clicks"):  # returned without any value; not returned at all
        assert (m[metric]["state"], m[metric]["current"], m[metric]["trend"]) == ("not_reported", None, [])
    assert (m["menu_clicks"]["state"], m["menu_clicks"]["current"]) == ("ok", 0)  # used before, so a real 0
    assert (m["call_clicks"]["state"], m["call_clicks"]["current"]) == ("ok", 0)
    assert m["call_clicks"]["change_state"] == "no_change" and m["call_clicks"]["change_pct"] is None


async def test_a_missing_day_is_a_gap_and_stops_the_comparison(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={"CALL_CLICKS": 2}, skip=[date(2026, 12, 16)])
    block = (await _get(seeded.owner_id, "performance", period="last_7_days"))["metrics"]["call_clicks"]
    assert (block["state"], block["current"], block["previous"]) == ("partial", 6, None)
    assert block["change_state"] == "not_enough_history" and block["compared_trend"] == []
    assert [p["value"] for p in block["trend"]] == [2, None, 2, 2]

    # The same gap in the compared period: the current total is whole, the comparison isn't possible.
    earlier = (await _get(seeded.owner_id, "performance", period="custom", date_from="2026-12-17",
                          date_to="2026-12-18"))["metrics"]["call_clicks"]
    assert (earlier["state"], earlier["current"], earlier["change_state"]) == ("ok", 4, "not_enough_history")


async def test_year_over_year_only_with_the_whole_period(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={"CALL_CLICKS": 1})
    thirty = (await _get(seeded.owner_id, "performance", compare="year"))["metrics"]["call_clicks"]
    assert thirty["compared"] == {"from": "2025-11-22", "to": "2025-12-18", "partial": False}
    assert (thirty["current"], thirty["previous"], thirty["change_state"]) == (27, 27, "no_change")
    longer = (await _get(seeded.owner_id, "performance", compare="year", period="custom", date_from="2026-10-01",
                         date_to="2026-12-18"))["metrics"]["call_clicks"]
    assert longer["current"] == 79 and longer["change_state"] == "not_enough_history" and longer["previous"] is None


async def test_expired_figures_are_not_shown(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={"CALL_CLICKS": 5}, at=NOW - timedelta(days=29))
    data = await _get(seeded.owner_id, "performance")
    assert data["metrics"]["call_clicks"]["current"] is None and data["coverage"]["included"] == 0


# --------------------------------------------------------------------------------------------------- states without data
async def test_every_reason_for_missing_figures_has_its_own_state(db_session, api):
    owner = (await _location(db_session, name="Waiting")).owner_id
    blocked = await _location(db_session, owner=owner, name="Blocked")
    db_session.add(GmbPerformanceSync(gmb_location_id=blocked.location_id, status="BLOCKED", reason="permission_denied"))
    await _location(db_session, owner=owner, name="Revoked", connected=False)
    quiet = await _location(db_session, owner=owner, name="Quiet")
    db_session.add(GmbPerformanceSync(gmb_location_id=quiet.location_id, status="OK", last_success_at=NOW))
    await db_session.flush()
    data = await _get(owner, "locations")
    states = {item["name"]: (item["performance"]["state"], item["performance"]["reason"], item["connection"])
              for item in data["locations"]}
    assert states == {
        "Waiting": ("not_synced_yet", None, "connected"),
        "Blocked": ("unavailable", "permission_denied", "connected"),
        "Revoked": ("reconnect_required", "access_revoked", "reconnect_required"),
        "Quiet": ("not_reported", "no_data_at_google", "connected"),
    }
    assert data["accounts"] == {"total": 4, "connected": 3}
    performance = await _get(owner, "performance")
    assert performance["metrics"]["impressions"]["state"] == "reconnect_required"
    assert all(b["current"] is None and b["trend"] == [] for b in performance["metrics"].values())
    assert {(m["name"], m["state"]) for m in performance["coverage"]["missing"]} == {
        ("Waiting", "not_synced_yet"), ("Blocked", "unavailable"), ("Revoked", "reconnect_required"),
        ("Quiet", "not_reported")}


async def test_after_a_failure_the_last_good_figures_stay_with_their_date(db_session, api):
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={"CALL_CLICKS": 1}, through=date(2026, 12, 12), status="RETRYING",
                       at=NOW - timedelta(days=6))
    item = (await _get(seeded.owner_id, "locations"))["locations"][0]
    assert item["performance"]["state"] == "ok" and item["performance"]["stale"] is True
    assert item["performance"]["data_through"] == "2026-12-12"
    block = (await _get(seeded.owner_id, "performance", period="this_month"))["metrics"]["call_clicks"]
    assert block["current"] == 12 and block["period"]["to"] == "2026-12-12"
    recent = (await _get(seeded.owner_id, "performance", period="custom", date_from="2026-12-15",
                         date_to="2026-12-18"))["metrics"]["call_clicks"]
    assert (recent["state"], recent["current"], recent["period"]) == ("unavailable", None, None)


async def test_the_flag_hides_google_figures_but_not_sendlo_data(db_session, api):
    api.gmb_analytics_enabled = False
    seeded = await _location(db_session)
    await _performance(db_session, seeded, per_day={"CALL_CLICKS": 1})
    db_session.add(_review(seeded, NOW - timedelta(days=1)))
    await db_session.flush()
    data = await _get(seeded.owner_id, "locations")
    assert data["google_performance_enabled"] is False
    assert data["locations"][0]["performance"]["state"] == "unavailable"
    assert (await _get(seeded.owner_id, "performance"))["metrics"]["call_clicks"]["current"] is None
    assert (await _get(seeded.owner_id, "keywords"))["state"] == "unavailable"
    assert (await _get(seeded.owner_id, "reviews"))["metrics"]["new_reviews"]["current"] == 1


async def test_a_user_without_locations_gets_empty_answers(db_session, api):
    nobody = uuid.uuid4()
    assert (await _get(nobody, "locations"))["locations"] == []
    for section in SECTIONS:
        await _get(nobody, section)
    performance = await _get(nobody, "performance")
    assert performance["metrics"]["impressions"]["current"] is None
    assert (await _get(nobody, "reviews"))["metrics"]["new_reviews"]["state"] == "not_connected"
    assert (await _get(nobody, "posts"))["metrics"]["posts_published"]["state"] == "not_connected"
    assert (await _get(nobody, "insights"))["insights"] == []
    assert (await _get(nobody, "compare-locations"))["locations"] == []


# --------------------------------------------------------------------------------------------------- several locations
async def test_combined_and_single_views(db_session, api):
    one = await _location(db_session, name="A")
    two = await _location(db_session, owner=one.owner_id, name="B")
    three = await _location(db_session, owner=one.owner_id, name="C")  # never synced
    await _performance(db_session, one, per_day={"CALL_CLICKS": 1, "BUSINESS_IMPRESSIONS_MOBILE_MAPS": 1})
    await _performance(db_session, two, per_day={"CALL_CLICKS": 3, "BUSINESS_IMPRESSIONS_MOBILE_MAPS": 1},
                       through=date(2026, 12, 17))
    data = await _get(one.owner_id, "performance", period="this_month")
    block = data["metrics"]["call_clicks"]
    # Both sides end where both locations have data; the third is named, not counted as 0.
    assert data["data_through"] == "2026-12-17" and block["period"]["to"] == "2026-12-17"
    assert (block["state"], block["current"], block["previous"]) == ("partial", 17 * 4, 17 * 4)
    assert data["coverage"] == {"included": 2, "total": 3, "missing": [
        {"location_id": str(three.location_id), "name": "C", "state": "not_synced_yet", "reason": None}]}
    assert data["notes"] == [analytics_service.IMPRESSIONS_NOTE]

    single = await _get(one.owner_id, "performance", period="this_month", location_id=str(one.location_id))
    assert single["metrics"]["call_clicks"]["current"] == 18 and single["coverage"]["total"] == 1

    rows = (await _get(one.owner_id, "compare-locations", period="this_month"))["locations"]
    assert {r["location"]["name"]: r["metrics"]["call_clicks"]["current"] for r in rows} == {"A": 17, "B": 51, "C": None}
    assert all(r["metrics"]["call_clicks"]["trend"] == [] for r in rows)


async def test_a_location_far_behind_is_left_out_instead_of_shortening_the_period(db_session, api):
    one = await _location(db_session, name="A")
    old = await _location(db_session, owner=one.owner_id, name="Old", connected=False)
    await _performance(db_session, one, per_day={"CALL_CLICKS": 1})
    await _performance(db_session, old, per_day={"CALL_CLICKS": 9}, through=date(2026, 12, 5), at=NOW - timedelta(days=13))
    data = await _get(one.owner_id, "performance", period="last_7_days")
    assert data["data_through"] == "2026-12-18" and data["metrics"]["call_clicks"]["current"] == 4
    assert data["metrics"]["call_clicks"]["state"] == "partial"
    assert data["coverage"]["missing"][0] == {"location_id": str(old.location_id), "name": "Old",
                                              "state": "reconnect_required", "reason": "no_data_for_period"}


async def test_a_metric_only_one_location_has_doesnt_make_the_total_incomplete(db_session, api):
    one = await _location(db_session, name="A")
    two = await _location(db_session, owner=one.owner_id, name="B")
    await _performance(db_session, one, per_day={"BUSINESS_BOOKINGS": 2})
    await _performance(db_session, two)
    block = (await _get(one.owner_id, "performance", period="yesterday"))["metrics"]["bookings"]
    assert (block["state"], block["current"]) == ("ok", 2)


# ---------------------------------------------------------------------------------------------------- tenant isolation
async def test_another_users_location_is_not_found(db_session, api):
    mine, theirs = await _location(db_session, name="Mine"), await _location(db_session, name="Theirs")
    for seeded in (mine, theirs):
        await _performance(db_session, seeded, per_day={"CALL_CLICKS": 5})
        db_session.add(_review(seeded, NOW - timedelta(days=1)))
    await db_session.flush()
    for section in SECTIONS:
        for wrong in (theirs.location_id, uuid.uuid4()):
            response = await _raw(mine.owner_id, section, location_id=str(wrong))
            assert response.status_code == 404, section
    # And combined views contain only the caller's own location.
    assert [i["name"] for i in (await _get(mine.owner_id, "locations"))["locations"]] == ["Mine"]
    assert (await _get(mine.owner_id, "performance", period="yesterday"))["metrics"]["call_clicks"]["current"] == 5
    assert (await _get(mine.owner_id, "reviews"))["metrics"]["new_reviews"]["current"] == 1
    assert len((await _get(mine.owner_id, "compare-locations"))["locations"]) == 1


async def test_a_disabled_location_is_not_part_of_analytics(db_session, api):
    seeded = await _location(db_session)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(enabled=False))
    data = await _get(seeded.owner_id, "locations")
    assert data["locations"] == [] and data["disabled_locations"] == 1
    assert (await _raw(seeded.owner_id, "performance", location_id=str(seeded.location_id))).status_code == 404


async def test_signing_in_is_required(api):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for section in ("locations", "compare-locations", *SECTIONS):
            assert (await client.get(f"/api/v1/gmb/analytics/{section}")).status_code == 401


@pytest.mark.parametrize("params", [
    {"period": "forever"}, {"compare": "decade"}, {"period": "custom"},
    {"period": "custom", "date_from": "2026-12-10", "date_to": "2026-12-01"},
    {"period": "custom", "date_from": "2026-12-10", "date_to": "2026-12-22"},
    {"period": "custom", "date_from": "2025-01-01", "date_to": "2026-12-01"},
])
async def test_invalid_ranges_are_refused(db_session, api, params):
    seeded = await _location(db_session)
    for section in ("performance", "reviews", "compare-locations", "insights"):
        assert (await _raw(seeded.owner_id, section, **params)).status_code == 422, section
    for month in ("2026-13", "0000-01", "december"):
        assert (await _raw(seeded.owner_id, "keywords", month=month)).status_code == 422


# ------------------------------------------------------------------------------------------------------------- keywords
async def test_keywords_never_turn_a_limit_into_a_number(db_session, api):
    one = await _location(db_session, name="A")
    two = await _location(db_session, owner=one.owner_id, name="B")
    repo = GmbPerformanceRepository(db_session)

    async def add(seeded, month, *terms):
        await repo.replace_keywords(seeded.location_id, month=month, keywords=[KeywordValue(*t) for t in terms],
                                    fetched_at=NOW, expires_at=NOW + timedelta(days=29))

    nov, oct_ = date(2026, 11, 1), date(2026, 10, 1)
    await add(one, nov, ("salon", 120, None), ("spa", None, 15), ("facial", 30, None))
    await add(two, nov, ("salon", 30, None), ("spa", 40, None), ("nails", None, 15))
    await add(one, oct_, ("salon", 90, None), ("spa", 60, None))
    await add(two, oct_, ("salon", 20, None))
    data = await _get(one.owner_id, "keywords")
    assert (data["state"], data["month"], data["available_months"]) == ("ok", "2026-11-01", ["2026-11-01", "2026-10-01"])
    assert data["keywords"] == [
        {"keyword": "salon", "impressions": 150, "fewer_than": None, "previous": 110, "difference": 40},
        {"keyword": "spa", "impressions": 40, "fewer_than": 55, "previous": None, "difference": None},
        {"keyword": "facial", "impressions": 30, "fewer_than": None, "previous": None, "difference": None},
        {"keyword": "nails", "impressions": None, "fewer_than": 15, "previous": None, "difference": None},
    ]
    assert (data["total"], data["locations_included"], data["locations_total"]) == (4, 2, 2)
    older = await _get(one.owner_id, "keywords", month="2026-10", limit=1)
    assert older["total"] == 2 and [k["keyword"] for k in older["keywords"]] == ["salon"]
    assert older["keywords"][0]["previous"] is None  # September isn't stored


# -------------------------------------------------------------------------------------------------------------- reviews
async def test_reviews_section(db_session, api):
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 5, 4.2)
    day = timedelta(days=1)
    db_session.add_all([
        _review(seeded, NOW - 1 * day, rating=5, replied_after=timedelta(hours=2)),
        _review(seeded, NOW - 2 * day, rating=4),
        _review(seeded, NOW - 9 * day, rating=2, replied_after=timedelta(hours=1)),
        _review(seeded, NOW - 60 * day, rating=5, replied_after=timedelta(hours=1)),
        _review(seeded, NOW - 90 * day, rating=None),
    ])
    await db_session.flush()
    data = await _get(seeded.owner_id, "reviews", period="last_7_days")
    m = data["metrics"]
    assert (m["new_reviews"]["current"], m["new_reviews"]["previous"], m["new_reviews"]["change_pct"]) == (2, 1, 100.0)
    assert (m["average_rating_new"]["current"], m["average_rating_new"]["difference"]) == (4.5, 2.5)
    assert (m["response_rate"]["current"], m["response_rate"]["difference"], m["response_rate"]["change_pct"]) == (50, -50, None)
    assert m["median_response_minutes"]["current"] == 120
    assert sum(p["value"] for p in m["new_reviews"]["trend"]) == 2 and len(m["new_reviews"]["trend"]) == 7
    assert data["totals"]["total_reviews"] == 5 and data["totals"]["average_rating"] == 4.2
    assert data["distribution"] == {"ratings": {"1": 0, "2": 1, "3": 0, "4": 1, "5": 2}, "based_on": 4, "complete": True}
    assert data["unanswered"]["count"] == 2


async def test_no_reviews_in_the_period_gives_no_rate_and_no_average(db_session, api):
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 0, None)
    data = await _get(seeded.owner_id, "reviews", period="last_7_days")
    m = data["metrics"]
    assert (m["new_reviews"]["state"], m["new_reviews"]["current"], m["new_reviews"]["change_state"]) == ("ok", 0, "no_change")
    for metric in ("response_rate", "average_rating_new", "median_response_minutes"):
        assert (m[metric]["state"], m[metric]["current"]) == ("unavailable", None)
    assert data["totals"]["total_reviews"] == 0 and data["totals"]["average_rating"] is None


async def test_a_review_deleted_at_google_is_no_longer_counted(db_session, api):
    """F2. Only when the latest sync has read all reviews; otherwise not seeing one proves nothing."""
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 1, 5.0)
    db_session.add_all([_review(seeded, NOW - timedelta(days=1)),
                        _review(seeded, NOW - timedelta(days=1), rating=1, seen=NOW - timedelta(hours=1))])
    await db_session.flush()
    data = await _get(seeded.owner_id, "reviews")
    assert data["metrics"]["new_reviews"]["current"] == 1 and data["distribution"]["ratings"]["1"] == 0
    await _totals(db_session, seeded, 1073, 4.7)
    data = await _get(seeded.owner_id, "reviews")
    assert data["metrics"]["new_reviews"]["current"] == 2
    # F1: the total is Google's, and the distribution says it isn't about all of them.
    assert data["totals"]["total_reviews"] == 1073
    assert (data["distribution"]["based_on"], data["distribution"]["complete"]) == (2, False)


async def test_a_capped_location_is_compared_only_as_far_back_as_it_was_read(db_session, api):
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 1073, 4.7)
    db_session.add_all([_review(seeded, NOW - timedelta(days=d)) for d in (1, 5, 10, 20)])
    await db_session.flush()
    week = (await _get(seeded.owner_id, "reviews", period="last_7_days"))["metrics"]["new_reviews"]
    assert (week["current"], week["previous"]) == (2, 1)
    month = (await _get(seeded.owner_id, "reviews", period="last_30_days"))["metrics"]["new_reviews"]
    assert (month["current"], month["previous"], month["change_state"]) == (4, None, "not_enough_history")


async def _review_sync(db, seeded, at: datetime, *, connected=True):
    await db.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(last_review_sync_at=at))
    await db.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(connected=connected))
    db.expire_all()


@pytest.mark.parametrize(("synced_days_ago", "connected", "state", "current"), [
    (1, False, "ok", 0),  # just lost: the figures are still good
    (3, True, "partial", 0),  # read for the first four of the seven days
    (10, False, "reconnect_required", None),
    (10, True, "unavailable", None),
])
async def test_reviews_that_were_not_read_are_not_zero(db_session, api, synced_days_ago, connected, state, current):
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 0, None)
    await _review_sync(db_session, seeded, NOW - timedelta(days=synced_days_ago), connected=connected)
    for location in (None, seeded.location_id):
        data = await _get(seeded.owner_id, "reviews", period="last_7_days", **({"location_id": location} if location else {}))
        block = data["metrics"]["new_reviews"]
        assert (block["state"], block["current"]) == (state, current)
        assert data["totals"]["total_reviews"] == 0  # known as of the last sync, whatever the dates
    row = (await _get(seeded.owner_id, "compare-locations", period="last_7_days"))["locations"][0]
    assert (row["metrics"]["new_reviews"]["state"], row["metrics"]["new_reviews"]["current"]) == (state, current)


async def test_a_location_that_is_no_longer_read_does_not_look_like_a_loss(db_session, api):
    one = await _location(db_session, name="A")
    lost = await _location(db_session, owner=one.owner_id, name="B")
    for seeded in (one, lost):
        await _totals(db_session, seeded, 4, 5.0)
    db_session.add_all([_review(one, NOW - timedelta(days=d)) for d in (1, 2, 9)])
    db_session.add_all([_review(lost, NOW - timedelta(days=d), seen=NOW - timedelta(days=8)) for d in (9, 10, 11, 12)])
    await db_session.flush()
    await _review_sync(db_session, lost, NOW - timedelta(days=8), connected=False)
    block = (await _get(one.owner_id, "reviews", period="last_7_days"))["metrics"]["new_reviews"]
    assert (block["state"], block["current"], block["previous"]) == ("partial", 2, 1)
    assert datetime.fromisoformat(block["synced_at"]) == NOW  # of the location the count is from
    # Read for half of the dates: a count, but nothing to compare it with.
    await _review_sync(db_session, lost, NOW - timedelta(days=4), connected=False)
    block = (await _get(one.owner_id, "reviews", period="last_7_days"))["metrics"]["new_reviews"]
    assert (block["state"], block["previous"], block["change_state"]) == ("partial", None, "not_enough_history")


async def test_combined_rating_is_weighted_by_the_number_of_reviews(db_session, api):
    one = await _location(db_session, name="A")
    two = await _location(db_session, owner=one.owner_id, name="B")
    await _totals(db_session, one, 300, 4.0)
    await _totals(db_session, two, 100, 5.0)
    totals = (await _get(one.owner_id, "reviews"))["totals"]
    assert (totals["total_reviews"], totals["average_rating"], totals["locations_with_total"]) == (400, 4.25, 2)


async def test_days_are_the_locations_own_days(db_session, api):
    """20:00 UTC on the 19th is the 20th in Kolkata and still the 19th in London."""
    at = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    india = await _location(db_session)  # no zone set: Asia/Kolkata
    london = await _location(db_session, zone="Europe/London")
    db_session.add_all([_review(india, at), _review(london, at)])
    await db_session.flush()
    for seeded, day in ((india, "2026-12-20"), (london, "2026-12-19")):
        trend = (await _get(seeded.owner_id, "reviews", period="last_7_days"))["metrics"]["new_reviews"]["trend"]
        assert [p["date"] for p in trend if p["value"]] == [day]
    items = [(await _get(s.owner_id, "locations"))["locations"][0] for s in (india, london)]
    assert [(i["time_zone"], i["time_zone_is_default"]) for i in items] == [("Asia/Kolkata", True), ("Europe/London", False)]


async def test_today_is_compared_with_yesterday_up_to_the_same_time(db_session, api):
    seeded = await _location(db_session)
    await _totals(db_session, seeded, 3, 5.0)
    db_session.add_all([
        _review(seeded, NOW - timedelta(hours=1)),
        _review(seeded, NOW - timedelta(hours=25)),  # yesterday 08:30
        _review(seeded, NOW - timedelta(hours=20)),  # yesterday 13:30, later than now
    ])
    await db_session.flush()
    block = (await _get(seeded.owner_id, "reviews", period="today"))["metrics"]["new_reviews"]
    assert (block["current"], block["previous"], block["note"]) == (1, 1, "same_time_yesterday")
    assert block["period"] == {"from": "2026-12-21", "to": "2026-12-21", "partial": True}


# -------------------------------------------------------------------------------------------------- posts and automation
def _post(seeded, **values) -> GmbPostGenerationAttempt:
    return GmbPostGenerationAttempt(
        gmb_location_id=seeded.location_id, post_type=GmbPostType.STANDARD if hasattr(GmbPostType, "STANDARD")
        else list(GmbPostType)[0], status=GmbPostGenerationStatus.SUCCEEDED, **values)


def _reply(seeded, review, **values) -> GmbReplyGenerationAttempt:
    return GmbReplyGenerationAttempt(
        gmb_location_id=seeded.location_id, gmb_review_id=review.id, attempt=1, is_current=True,
        status=GmbReplyGenerationStatus.SUCCEEDED, **values)


async def test_posts_section(db_session, api):
    seeded = await _location(db_session)
    ago = lambda **kw: NOW - timedelta(**kw)  # noqa: E731
    db_session.add_all([
        _post(seeded, workflow_status="PUBLISHED", published_at=ago(days=1), publish_attempted_at=ago(days=1)),
        _post(seeded, workflow_status="PUBLISHED", published_at=ago(days=2), publish_attempted_at=ago(days=2)),
        _post(seeded, workflow_status="EDITED", published_at=ago(days=9), publish_attempted_at=ago(days=9)),
        _post(seeded, workflow_status="PUBLISH_FAILED", publish_attempted_at=ago(days=3)),
        _post(seeded, workflow_status="GENERATED"),
        _post(seeded, workflow_status=None),
    ])
    await db_session.flush()
    data = await _get(seeded.owner_id, "posts", period="last_7_days")
    m = data["metrics"]
    assert (m["posts_published"]["current"], m["posts_published"]["previous"]) == (2, 1)
    assert m["posts_published"]["source"] == "sendlo" and m["posts_failed"]["current"] == 1
    assert (m["publish_success_rate"]["current"], m["publish_success_rate"]["previous"]) == (66.7, 100)
    assert data["scheduled"] == {"count": 0, "next_at": None} and data["per_post_metrics"] == "not_reported"
    assert data["last_published_at"] == "2026-12-20T04:00:00Z"


async def test_automation_section(db_session, api):
    seeded = await _location(db_session)
    reviews = [_review(seeded, NOW - timedelta(days=d)) for d in (1, 2, 3, 4)]
    db_session.add_all(reviews)
    db_session.add(GmbAutomationSettings(gmb_location_id=seeded.location_id, reply_mode="AUTO_4_5"))
    await db_session.flush()
    at = NOW - timedelta(days=1)
    db_session.add_all([
        _reply(seeded, reviews[0], origin="AUTOMATION", workflow_status="PUBLISHED", published_at=at),
        _reply(seeded, reviews[1], origin="OWNER", workflow_status="PUBLISHED", published_at=at),
        # Someone had already replied at Google: neither published by Sendlo nor a failure.
        _reply(seeded, reviews[2], origin="AUTOMATION", workflow_status="CONFLICT", publish_attempted_at=at),
        _reply(seeded, reviews[3], origin="AUTOMATION", workflow_status="PUBLISH_FAILED", publish_attempted_at=at),
        _post(seeded, workflow_status="PUBLISHED", published_at=at, approved_by="AUTOMATION_RULE"),
    ])
    await db_session.flush()
    data = await _get(seeded.owner_id, "automation", period="last_7_days")
    assert {k: b["current"] for k, b in data["metrics"].items()} == {
        "auto_replies_published": 1, "approved_replies_published": 1, "auto_replies_failed": 1, "auto_posts_published": 1}
    assert data["metrics"]["auto_replies_published"]["change_state"] == "new"
    assert data["locations"][0]["reply_mode"] == "AUTO_4_5" and data["active_post_series"] == 0


# ------------------------------------------------------------------------------------------------------------- insights
_CMP = resolve_comparison(period="last_7_days", today=date(2026, 12, 21))


def _block(metric, current, previous, unit="count"):
    return metric_block(metric, source="google", comparison=_CMP, current=current, previous=previous, unit=unit)


def _insights(*, impressions=(0, 0), actions=(0, 0), calls=(0, 0), website=(0, 0), new=(0, 0), rate=(None, None),
              rating=(None, None), unanswered=0, failed=0, last=None, scheduled=0):
    found = build_insights(
        performance={"impressions": _block("impressions", *impressions), "customer_actions": _block("a", *actions),
                     "call_clicks": _block("call_clicks", *calls), "website_clicks": _block("website_clicks", *website)},
        reviews={"metrics": {"new_reviews": _block("new_reviews", *new),
                             "response_rate": _block("response_rate", *rate, unit="percent"),
                             "average_rating_new": _block("average_rating_new", *rating, unit="rating")},
                 "unanswered": {"by_location": [{"location_id": uuid.uuid4(), "name": "A", "count": unanswered}]}},
        posts={"metrics": {"posts_failed": _block("posts_failed", failed, 0)}, "last_published_at": last,
               "scheduled": {"count": scheduled}},
        locations=[], now=NOW)
    return [i.code for i in found], found


@pytest.mark.parametrize(("values", "codes"), [
    ({"impressions": (110, 100)}, ["impressions_up"]),
    ({"impressions": (109, 100)}, []),
    ({"impressions": (90, 100)}, ["impressions_down"]),
    ({"impressions": (91, 100)}, []),
    ({"impressions": (rules.MIN_IMPRESSIONS, 10)}, ["impressions_up"]),
    ({"impressions": (rules.MIN_IMPRESSIONS - 1, 10)}, []),  # too few to mean anything
    ({"impressions": (500, 0)}, []),  # new, no percentage
    ({"impressions": (500, None)}, []),  # nothing to compare with
    ({"actions": (20, 10)}, ["actions_up"]),
    ({"actions": (19, 10)}, []),
    ({"calls": (12, 10), "website": (8, 10)}, ["calls_and_website_diverge"]),
    ({"calls": (12, 10), "website": (12, 10)}, []),
    ({"calls": (9, 8), "website": (8, 10)}, []),  # too few calls
    ({"new": (5, 5), "rate": (85.0, 90.0)}, ["response_rate_down"]),
    ({"new": (5, 5), "rate": (85.1, 90.0)}, []),
    ({"new": (4, 5), "rate": (0.0, 90.0)}, []),
    ({"new": (5, 5), "rate": (95.0, 90.0)}, []),
    ({"new": (5, 5), "rating": (4.0, 4.5)}, ["new_rating_down"]),
    ({"new": (5, 5), "rating": (4.1, 4.5)}, []),
    ({"new": (5, 5), "rating": (5.0, 4.5)}, ["new_rating_up"]),
    ({"unanswered": 1}, ["unanswered_reviews"]),
    ({"failed": 1}, ["posts_failed"]),
    ({"last": NOW - timedelta(days=14)}, ["no_recent_post"]),
    ({"last": NOW - timedelta(days=13)}, []),
    ({"last": NOW - timedelta(days=30), "scheduled": 1}, []),
    ({}, []),
])
async def test_insight_thresholds(values, codes):
    assert _insights(**values)[0] == codes


async def test_insights_carry_their_evidence_and_claim_no_cause():
    codes, found = _insights(impressions=(200, 100), calls=(20, 10), website=(5, 10), unanswered=6, failed=2,
                             last=NOW - timedelta(days=20))
    assert codes == ["unanswered_reviews", "posts_failed", "calls_and_website_diverge", "no_recent_post", "impressions_up"]
    top = found[-1]
    assert (top.current, top.previous, top.change_pct) == (200, 100, 100.0)
    assert top.period.date_from == _CMP.current.date_from and top.compared.date_to == _CMP.compared.date_to
    text = " ".join(f"{i.title} {i.detail}".lower() for i in found)
    assert not any(word in text for word in ("because", "due to", "caused", "thanks to", "led to", "result of"))


async def test_insights_endpoint(db_session, api):
    seeded = await _location(db_session, name="Branch 2")
    await _totals(db_session, seeded, 2, 5.0)
    db_session.add_all([_review(seeded, NOW - timedelta(days=d)) for d in (1, 2)])
    await db_session.flush()
    insights = (await _get(seeded.owner_id, "insights"))["insights"]
    assert [(i["code"], i["title"], i["location_id"]) for i in insights] == [
        ("unanswered_reviews", "2 reviews have no reply", str(seeded.location_id))]
    assert "Branch 2" in insights[0]["detail"]
