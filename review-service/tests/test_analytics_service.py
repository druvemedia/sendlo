"""Service-layer tests for `AnalyticsService` (RC-6) — read-only owner
analytics over the operational tables. Rollback `db_session` scope, no HTTP.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import GeneratedReviewStatus
from app.repositories.analytics_repository import AnalyticsRepository
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.period import DateRange
from sendlo_shared.utils import utcnow
from tests._rc4_helpers import RaisingGenerator, drive_to_review_collected, make_service
from tests._rc6_helpers import analytics_svc, drive_full, seed, set_session_time

pytestmark = pytest.mark.asyncio


def _range(days_back: int = 7) -> DateRange:
    today = utcnow().date()
    return DateRange(date_from=today - timedelta(days=days_back - 1), date_to=today)


async def test_empty_business_is_all_zeros(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    out = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    assert out["campaigns_in_scope"] == 1
    assert all(v == 0 for v in out["totals"].values())
    assert out["conversions"]["overall"]["pct"] is None


async def test_full_funnel_counts(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    # one session at each stage
    for stage in ("started", "rated", "questionnaire", "collected", "generated", "edited", "copied", "redirected"):
        await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after=stage)
    # two PRIVATE (1-3 star) sessions
    await drive_full(db_session, campaign, service_ids=[], rating=2, stop_after="rated")
    await drive_full(db_session, campaign, service_ids=[], rating=1, stop_after="rated")

    t = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    tot = t["totals"]
    assert tot["sessions_started"] == 10          # 8 google + 2 private
    assert tot["rating_selected"] == 9            # all but the "started"-only one
    assert tot["rated_positive"] == 7             # google sessions that got past "started"
    assert tot["rated_negative"] == 2
    assert tot["service_selected"] == 6           # questionnaire..redirected
    assert tot["questionnaire_completed"] == 6
    assert tot["reviews_collected"] == 5          # collected..redirected
    assert tot["reviews_generated"] == 4          # generated..redirected
    assert tot["reviews_edited"] == 1
    assert tot["reviews_copied"] == 2             # copied + redirected
    assert tot["google_redirected"] == 1


async def test_conversions_math(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    for stage in ("started", "collected", "collected", "generated", "redirected"):
        await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after=stage)
    out = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    c = out["conversions"]
    # 5 started, 4 collected -> 80.0
    assert c["questionnaire_completed_to_collected"]["denominator"] == 4
    assert c["session_to_rating"]["numerator"] == 4
    assert c["session_to_rating"]["denominator"] == 5
    assert c["session_to_rating"]["pct"] == 80.0
    assert c["overall"]["numerator"] == 1 and c["overall"]["denominator"] == 5
    assert c["overall"]["pct"] == 20.0


async def test_utc_day_boundary(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    day = utcnow().date() - timedelta(days=2)
    s_late = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="collected")
    await set_session_time(db_session, s_late, datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).replace(hour=23, minute=59, second=59))
    s_next = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="collected")
    await set_session_time(db_session, s_next, datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))

    svc = analytics_svc(db_session)
    only_day = await svc.overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None,
        date_range=DateRange(date_from=day, date_to=day),
    )
    assert only_day["totals"]["sessions_started"] == 1
    assert only_day["totals"]["reviews_collected"] == 1

    incl_next = await svc.overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None,
        date_range=DateRange(date_from=day, date_to=day + timedelta(days=1)),
    )
    assert incl_next["totals"]["sessions_started"] == 2


async def test_business_isolation_between_users(db_session):
    biz_a, _, camp_a, services, user_a = await seed(db_session)
    biz_b, _, camp_b, _, user_b = await seed(db_session, user_id=uuid.uuid4())
    await drive_full(db_session, camp_a, service_ids=[services["haircut"].id], stop_after="redirected")
    await drive_full(db_session, camp_b, service_ids=[services["haircut"].id], stop_after="collected")

    svc = analytics_svc(db_session)
    a = await svc.overview(user_id=user_a, business_id=biz_a.id, campaign_id=None, location_id=None, date_range=_range())
    assert a["totals"]["sessions_started"] == 1 and a["totals"]["google_redirected"] == 1
    # user A cannot query business B
    with pytest.raises(NotFoundException):
        await svc.overview(user_id=user_a, business_id=biz_b.id, campaign_id=None, location_id=None, date_range=_range())


async def test_campaign_and_location_scoping(db_session):
    biz, loc, camp1, services, user_id = await seed(db_session)
    # a second campaign under the same location
    from app.core.config import get_settings
    from app.repositories.business_repository import BusinessRepository
    from app.repositories.campaign_repository import CampaignRepository
    from app.repositories.location_repository import LocationRepository
    from app.services.campaign_service import CampaignService

    camp2 = await CampaignService(
        settings=get_settings(),
        business_repo=BusinessRepository(db_session),
        location_repo=LocationRepository(db_session),
        campaign_repo=CampaignRepository(db_session),
    ).create(user_id=user_id, location_id=loc.id, name="Second QR")

    await drive_full(db_session, camp1, service_ids=[services["haircut"].id], stop_after="collected")
    await drive_full(db_session, camp1, service_ids=[services["haircut"].id], stop_after="started")
    await drive_full(db_session, camp2, service_ids=[services["haircut"].id], stop_after="redirected")

    svc = analytics_svc(db_session)
    all_ = await svc.overview(user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range())
    assert all_["totals"]["sessions_started"] == 3

    one = await svc.overview(user_id=user_id, business_id=biz.id, campaign_id=camp1.id, location_id=None, date_range=_range())
    assert one["totals"]["sessions_started"] == 2 and one["totals"]["google_redirected"] == 0

    with pytest.raises(NotFoundException):
        await svc.overview(user_id=user_id, business_id=biz.id, campaign_id=uuid.uuid4(), location_id=None, date_range=_range())
    with pytest.raises(NotFoundException):
        await svc.overview(user_id=user_id, business_id=biz.id, campaign_id=None, location_id=uuid.uuid4(), date_range=_range())

    # owned location with data resolves
    loc_ok = await svc.overview(user_id=user_id, business_id=biz.id, campaign_id=None, location_id=loc.id, date_range=_range())
    assert loc_ok["totals"]["sessions_started"] == 3


async def test_abandoned_sessions(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    s = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="questionnaire")
    s.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    out = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    assert out["totals"]["sessions_abandoned"] == 1
    # a redirected session is NOT abandoned even if expired
    s2 = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="redirected")
    s2.expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    out2 = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    assert out2["totals"]["sessions_abandoned"] == 1


async def test_ratings_distribution(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    for r in (5, 5, 4, 3, 1):
        await drive_full(db_session, campaign, service_ids=[services["haircut"].id], rating=r, stop_after="rated")
    out = await analytics_svc(db_session).ratings(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    assert out["distribution"] == {"1": 1, "2": 0, "3": 1, "4": 1, "5": 2}
    assert out["positive"] == 3 and out["negative"] == 2 and out["total"] == 5
    assert out["average"] == round((5 + 5 + 4 + 3 + 1) / 5, 2)


async def test_service_performance(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="copied")
    await drive_full(db_session, campaign, service_ids=[services["haircut"].id, services["nails"].id], stop_after="questionnaire")
    out = await analytics_svc(db_session).services(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    by_slug = {r["service_slug"]: r for r in out["services"]}
    assert by_slug["haircut"]["times_selected"] == 2
    assert by_slug["haircut"]["sessions_completed"] == 2
    assert by_slug["haircut"]["reviews_generated"] == 1
    assert by_slug["haircut"]["reviews_copied"] == 1
    assert by_slug["nails"]["times_selected"] == 1
    assert by_slug["nails"]["reviews_copied"] == 0


async def test_timeseries_dense_and_generated_path(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    day0 = utcnow().date() - timedelta(days=3)
    s1 = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="generated")
    await set_session_time(db_session, s1, datetime.combine(day0, datetime.min.time(), tzinfo=timezone.utc).replace(hour=12))
    s2 = await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="generated")
    await set_session_time(db_session, s2, datetime.combine(day0 + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc).replace(hour=12))

    svc = analytics_svc(db_session)
    dr = DateRange(date_from=day0, date_to=day0 + timedelta(days=3))
    ts = await svc.timeseries(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None,
        metric="reviews_generated", date_range=dr,
    )
    vals = {p["date"]: p["value"] for p in ts["points"]}
    assert len(ts["points"]) == 4
    assert vals[day0.isoformat()] == 1
    assert vals[(day0 + timedelta(days=1)).isoformat()] == 0
    assert vals[(day0 + timedelta(days=2)).isoformat()] == 1

    ts2 = await svc.timeseries(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None,
        metric="sessions_started", date_range=dr,
    )
    assert sum(p["value"] for p in ts2["points"]) == 2


async def test_generation_error_kinds_via_repo(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    session = await drive_to_review_collected(db_session, campaign, service_ids=[services["haircut"].id])
    from sendlo_shared.exceptions import ExternalServiceException

    with pytest.raises(ExternalServiceException):
        await make_service(db_session, generator=RaisingGenerator(RuntimeError("boom"))).generate(
            campaign.public_token, session_token=session.session_token, regenerate=False
        )
    repo = AnalyticsRepository(db_session)
    f = datetime.combine(utcnow().date() - timedelta(days=7), datetime.min.time(), tzinfo=timezone.utc)
    t = datetime.combine(utcnow().date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    kinds = await repo.generation_error_kinds([campaign.id], f, t)
    assert kinds.get("PROVIDER_ERROR") == 1
    succeeded, failed = await repo.generation_session_sets([campaign.id], f, t)
    assert len(succeeded) == 0 and len(failed) == 1


async def test_campaigns_summary_and_deltas(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after="redirected")
    out = await analytics_svc(db_session).campaigns(
        user_id=user_id, business_id=biz.id, location_id=None, date_range=_range()
    )
    assert len(out["campaigns"]) == 1
    row = out["campaigns"][0]
    assert row["campaign_id"] == str(campaign.id)
    assert row["sessions_started"] == 1 and row["google_redirects"] == 1
    assert row["redirect_conversion_pct"] == 100.0

    ov = await analytics_svc(db_session).overview(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    # previous period had no data -> growth None
    assert ov["deltas_vs_previous_period"]["sessions_started"] is None


async def test_funnel_endpoint_shape(db_session):
    biz, loc, campaign, services, user_id = await seed(db_session)
    for stage in ("collected", "redirected"):
        await drive_full(db_session, campaign, service_ids=[services["haircut"].id], stop_after=stage)
    out = await analytics_svc(db_session).funnel(
        user_id=user_id, business_id=biz.id, campaign_id=None, location_id=None, date_range=_range()
    )
    assert [s["key"] for s in out["stages"]][0] == "sessions_started"
    assert out["stages"][0]["count"] == 2
    assert out["stages"][0]["step_conversion_pct"] is None
    assert out["overall_conversion_pct"] == 50.0
