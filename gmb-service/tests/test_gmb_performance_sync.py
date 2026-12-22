"""Task 16: the Google performance sync — what is stored, for how long, for whom, and what a failure does.

Runs against the real schema with the rollback `db_session`; Google is the fake client.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.models.gmb_performance import GmbPerformanceDaily, GmbPerformanceKeyword, GmbPerformanceSync
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_performance_repository import GmbPerformanceRepository, KeywordValue
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.audit.collector import PERFORMANCE_METRICS
from app.services.google_client import (
    GoogleAuthExpiredError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from app.services.oauth_service import GmbOAuthService
from app.services.performance_sync_service import OPTIONAL_METRICS, PerformanceSyncService, parse_daily_values
from sendlo_shared.exceptions import ExternalServiceException
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.series_test_utils import SeededLocation, seed_location

pytestmark = pytest.mark.asyncio

CALLS, MENU = "CALL_CLICKS", "BUSINESS_FOOD_MENU_CLICKS"


def _settings(**over):
    return get_settings().model_copy(update={"gmb_analytics_enabled": True, "gmb_performance_sync_jitter_seconds": 0, **over})


def _point(day: date, value: int | None) -> dict:
    point = {"date": {"year": day.year, "month": day.month, "day": day.day}}
    return point if value is None else {**point, "value": str(value)}


def google_answer(series: dict[str, dict[date, int | None]]) -> dict:
    return {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": [
        {"dailyMetric": metric, "timeSeries": {"datedValues": [_point(d, v) for d, v in days.items()]}}
        for metric, days in series.items()
    ]}]}


class PerformanceGoogle(FakeGoogleBusinessProfileClient):
    """Answers the performance calls from `series` like Google: only the metrics and days asked for. `failures` are
    raised one per daily call, `optional_error` for the request with the optional metrics."""

    def __init__(self, series=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.series: dict[str, dict[date, int | None]] = series or {}
        self.failures: list[Exception] = []
        self.optional_error: Exception | None = None
        self.keywords: dict[date, list] = {}  # month -> pages, or an exception
        self.daily_calls: list[dict] = []
        self.keyword_calls: list[tuple[date, str | None]] = []
        self.before_answer = None  # awaited before a daily answer: something that happens while Google is busy

    async def fetch_daily_metrics(self, *, access_token, location_resource, metrics, start, end):
        self.daily_calls.append(
            {"token": access_token, "location": location_resource, "metrics": metrics, "start": start, "end": end})
        if self.failures:
            raise self.failures.pop(0)
        if self.optional_error is not None and set(metrics) == set(OPTIONAL_METRICS):
            raise self.optional_error
        if self.before_answer is not None:
            hook, self.before_answer = self.before_answer, None
            await hook()
        return google_answer({
            m: {d: v for d, v in days.items() if start <= d <= end} for m, days in self.series.items() if m in metrics})

    async def list_search_keywords_monthly(self, *, access_token, location_resource, start, end, page_token=None):
        assert start == end  # Google adds the months of one request together
        self.keyword_calls.append((start, page_token))
        pages = self.keywords.get(start, [{}])
        if isinstance(pages, Exception):
            raise pages
        return pages[int(page_token or 0)]


def _service(db, google, settings=None) -> PerformanceSyncService:
    settings = settings or _settings()
    oauth = GmbOAuthService(settings=settings, oauth_state_repo=OAuthStateRepository(db),
                            gmb_account_repo=GmbAccountRepository(db), google_client=google)
    return PerformanceSyncService(session=db, settings=settings, google_client=google, oauth_service=oauth)


async def _claim(db, location_id, *, now=None) -> uuid.UUID | None:
    repo = GmbPerformanceRepository(db)
    claimed = dict(await repo.claim_due(now=now or datetime.now(timezone.utc), limit=1000, ttl_seconds=600))
    for other in claimed.keys() - {location_id}:  # leave the test's other locations as they were
        await repo.finish(other, claim_token=claimed[other])
    return claimed.get(location_id)


async def _sync(db, google, location_id, settings=None):
    token = await _claim(db, location_id)
    assert token is not None
    return await _service(db, google, settings).sync(location_id, claim_token=token)


async def _make_due(db, location_id) -> None:
    await db.execute(update(GmbPerformanceSync).where(GmbPerformanceSync.gmb_location_id == location_id)
                     .values(next_run_at=None))


async def _state(db, location_id) -> GmbPerformanceSync | None:
    return await GmbPerformanceRepository(db).get_sync(location_id)


async def _rows(db, location_id, metric=CALLS) -> dict[date, int | None]:
    daily = GmbPerformanceDaily
    rows = await db.execute(select(daily.date, daily.value).where(
        daily.gmb_location_id == location_id, daily.metric == metric).order_by(daily.date))
    return {day: value for day, value in rows}


async def _count(db, model, location_id) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(model.gmb_location_id == location_id))


def _days(n=5, *, value=3) -> dict[date, int]:
    last = datetime.now(timezone.utc).date() - timedelta(days=3)
    return {last - timedelta(days=i): value for i in range(n)}


# ----------------------------------------------------------------------------------------------------- content
async def test_a_day_without_a_value_is_stored_as_google_said_and_a_missing_day_has_no_row(db_session):
    seeded = await seed_location(db_session)
    last = datetime.now(timezone.utc).date() - timedelta(days=3)
    google = PerformanceGoogle({CALLS: {last: 4, last - timedelta(days=1): None, last - timedelta(days=3): 0}})
    result = await _sync(db_session, google, seeded.location_id)

    assert result.saved and result.rows == 3
    rows = await _rows(db_session, seeded.location_id)
    assert rows == {last: 4, last - timedelta(days=1): None, last - timedelta(days=3): 0}
    values = await GmbPerformanceRepository(db_session).daily_values(
        [seeded.location_id], metrics=[CALLS], date_from=last - timedelta(days=5), date_to=last,
        now=datetime.now(timezone.utc))
    # No value means 0 in Google's format; the day that wasn't returned stays unknown.
    assert values[seeded.location_id][CALLS] == {last: 4, last - timedelta(days=1): 0, last - timedelta(days=3): 0}


async def test_only_raw_daily_values_are_stored_with_their_own_expiry(db_session):
    """D1: nothing derived is stored, and no row can outlive the retention."""
    seeded = await seed_location(db_session)
    await _sync(db_session, PerformanceGoogle({CALLS: _days(400)}), seeded.location_id)
    row = (await db_session.scalars(select(GmbPerformanceDaily).where(
        GmbPerformanceDaily.gmb_location_id == seeded.location_id).limit(1))).one()
    assert row.expires_at - row.fetched_at == timedelta(days=29) < timedelta(days=30)
    assert {c.name for c in GmbPerformanceDaily.__table__.c} == {
        "gmb_location_id", "metric", "date", "value", "fetched_at", "expires_at"}


async def test_retention_cannot_be_configured_above_30_days(monkeypatch):
    from pydantic import ValidationError

    from app.core.config import Settings

    monkeypatch.setenv("GMB_PERFORMANCE_RETENTION_DAYS", "31")
    with pytest.raises(ValidationError):
        Settings()


async def test_one_request_covers_the_whole_history_and_ends_where_google_has_data(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    await _sync(db_session, google, seeded.location_id)
    today = datetime.now(timezone.utc).date()
    main, optional = google.daily_calls
    assert main["metrics"] == list(PERFORMANCE_METRICS) and optional["metrics"] == list(OPTIONAL_METRICS)
    assert main["end"] == today - timedelta(days=3) and (main["end"] - main["start"]).days == 399
    assert main["location"].startswith("locations/")
    assert "BUSINESS_CONVERSATIONS" not in main["metrics"] + optional["metrics"]


async def test_syncing_again_replaces_the_window(db_session):
    """Repeats change nothing, corrections are taken over, and days Google no longer returns disappear."""
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days(5, value=3), MENU: _days(5, value=1)})
    await _sync(db_session, google, seeded.location_id)
    before = await _count(db_session, GmbPerformanceDaily, seeded.location_id)
    await _make_due(db_session, seeded.location_id)
    await _sync(db_session, google, seeded.location_id)
    assert await _count(db_session, GmbPerformanceDaily, seeded.location_id) == before == 10

    corrected = _days(4, value=7)
    google.series = {CALLS: corrected}
    await _make_due(db_session, seeded.location_id)
    await _sync(db_session, google, seeded.location_id)
    assert await _rows(db_session, seeded.location_id) == corrected
    assert await _rows(db_session, seeded.location_id, MENU) == {}


async def test_rejected_optional_metrics_dont_cost_the_main_figures(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days(), MENU: _days(value=2)})
    await _sync(db_session, google, seeded.location_id)
    google.optional_error = ExternalServiceException("INVALID_ARGUMENT")
    await _make_due(db_session, seeded.location_id)
    result = await _sync(db_session, google, seeded.location_id)
    assert result.saved and result.status.value == "OK"
    assert len(await _rows(db_session, seeded.location_id)) == 5
    assert len(await _rows(db_session, seeded.location_id, MENU)) == 5  # kept, until it expires


async def test_malformed_entries_are_ignored():
    raw = google_answer({CALLS: {date(2026, 12, 1): 2}})
    raw["multiDailyMetricTimeSeries"] += [None, {}, {"dailyMetricTimeSeries": [None, {"dailyMetric": None}, {
        "dailyMetric": CALLS, "timeSeries": {"datedValues": [None, {"value": "9"}, _point(date(2026, 12, 1), 3)]}}]}]
    assert parse_daily_values(raw) == {CALLS: {date(2026, 12, 1): 5}}
    assert parse_daily_values({}) == {}


# ---------------------------------------------------------------------------------------------------- keywords
def _months() -> tuple[date, date]:
    first = (datetime.now(timezone.utc).date() - timedelta(days=3)).replace(day=1)
    last = (first - timedelta(days=1)).replace(day=1)
    return last, (last - timedelta(days=1)).replace(day=1)


async def test_keywords_keep_the_threshold_apart_from_a_number_and_follow_pages(db_session):
    seeded = await seed_location(db_session)
    last, before = _months()
    google = PerformanceGoogle({CALLS: _days()})
    google.keywords = {last: [
        {"searchKeywordsCounts": [{"searchKeyword": "salon", "insightsValue": {"value": "120"}}], "nextPageToken": "1"},
        {"searchKeywordsCounts": [{"searchKeyword": "hair spa", "insightsValue": {"threshold": "15"}},
                                  {"searchKeyword": "nothing", "insightsValue": {}}]},
    ], before: [{"searchKeywordsCounts": [{"searchKeyword": "salon", "insightsValue": {"value": "90"}}]}]}
    result = await _sync(db_session, google, seeded.location_id)
    assert result.keywords == 3 and google.keyword_calls == [(last, None), (last, "1"), (before, None)]
    terms = await GmbPerformanceRepository(db_session).keywords(
        [seeded.location_id], months=[last], now=datetime.now(timezone.utc))
    assert {(k.keyword, k.value, k.threshold) for k in terms} == {("salon", 120, None), ("hair spa", None, 15)}


async def test_keywords_are_read_weekly_and_a_failure_keeps_the_stored_ones(db_session):
    seeded = await seed_location(db_session)
    last, _ = _months()
    google = PerformanceGoogle({CALLS: _days()})
    google.keywords = {last: [{"searchKeywordsCounts": [{"searchKeyword": "salon", "insightsValue": {"value": "1"}}]}]}
    await _sync(db_session, google, seeded.location_id)
    await _make_due(db_session, seeded.location_id)
    await _sync(db_session, google, seeded.location_id)
    assert len(google.keyword_calls) == 2  # both by the first sync

    await db_session.execute(update(GmbPerformanceSync).where(
        GmbPerformanceSync.gmb_location_id == seeded.location_id
    ).values(next_run_at=None, keywords_synced_at=datetime.now(timezone.utc) - timedelta(days=8)))
    google.keywords = {last: ExternalServiceException("boom")}
    result = await _sync(db_session, google, seeded.location_id)
    assert result.saved and result.status.value == "OK"
    assert await _count(db_session, GmbPerformanceKeyword, seeded.location_id) == 1
    state = await _state(db_session, seeded.location_id)
    assert datetime.now(timezone.utc) - state.keywords_synced_at > timedelta(days=7)  # so the next sync tries again


# ---------------------------------------------------------------------------------------------------- failures
async def test_success_records_freshness_and_schedules_the_next_day(db_session):
    seeded = await seed_location(db_session)
    await _sync(db_session, PerformanceGoogle({CALLS: _days()}), seeded.location_id)
    state = await _state(db_session, seeded.location_id)
    assert (state.status, state.reason, state.failures, state.claim_token) == ("OK", None, 0, None)
    assert state.data_through == datetime.now(timezone.utc).date() - timedelta(days=3)
    assert state.next_run_at - state.last_success_at == timedelta(days=1)
    assert await _claim(db_session, seeded.location_id) is None  # not due
    assert await _claim(db_session, seeded.location_id, now=state.next_run_at) is not None


@pytest.mark.parametrize(
    ("error", "status", "reason", "at_least", "at_most"),
    [
        (GoogleRateLimitedError("quota", retry_after_seconds=7200), "RETRYING", "rate_limited", 7200, 7200),
        (GoogleRateLimitedError("quota", retry_after_seconds=None), "RETRYING", "rate_limited", 900, 900),
        (GoogleRateLimitedError("quota", retry_after_seconds=5), "RETRYING", "rate_limited", 900, 900),
        (ExternalServiceException("503"), "RETRYING", "google_error", 900, 900),
        (GooglePermissionDeniedError("denied"), "BLOCKED", "permission_denied", 86400, 86400),
        (GooglePermissionDeniedError("API has not been used in project"), "BLOCKED", "api_not_enabled", 86400, 86400),
        (GoogleResourceNotFoundError("gone"), "BLOCKED", "not_found", 86400, 86400),
    ],
)
async def test_a_failure_keeps_the_last_good_data(db_session, error, status, reason, at_least, at_most):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    await _sync(db_session, google, seeded.location_id)
    good = await _state(db_session, seeded.location_id)
    success_at, through = good.last_success_at, good.data_through
    await _make_due(db_session, seeded.location_id)

    google.failures = [error]
    result = await _sync(db_session, google, seeded.location_id)
    assert (result.status.value, result.reason) == (status, reason)
    assert await _rows(db_session, seeded.location_id) == _days()
    state = await _state(db_session, seeded.location_id)
    assert (state.status, state.reason) == (status, reason)
    assert (state.last_success_at, state.data_through) == (success_at, through)  # still says how old the data is
    delay = (state.next_run_at - state.last_attempt_at).total_seconds()
    assert at_least <= delay <= at_most


async def test_the_delay_grows_with_every_failure_up_to_a_limit_and_resets(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    delays = []
    for _ in range(7):
        google.failures = [ExternalServiceException("503")]
        await _sync(db_session, google, seeded.location_id)
        state = await _state(db_session, seeded.location_id)
        delays.append((state.next_run_at - state.last_attempt_at).total_seconds())
        await _make_due(db_session, seeded.location_id)
    assert delays == [900, 1800, 3600, 7200, 14400, 21600, 21600]
    await _sync(db_session, google, seeded.location_id)
    assert (await _state(db_session, seeded.location_id)).failures == 0


async def test_a_rejected_token_is_refreshed_once(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    google.failures = [GoogleAuthExpiredError("401")]
    assert (await _sync(db_session, google, seeded.location_id)).status.value == "OK"
    assert google.refresh_calls == 1
    assert google.daily_calls[0]["token"] == "fake-token" != google.daily_calls[1]["token"]

    await _make_due(db_session, seeded.location_id)
    google.failures = [GoogleAuthExpiredError("401"), GoogleAuthExpiredError("401")]
    result = await _sync(db_session, google, seeded.location_id)
    assert (result.status.value, result.reason) == ("RETRYING", "auth_expired")
    assert google.refresh_calls == 2


async def test_revoked_access_asks_for_a_reconnect_and_continues_after_it(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    await _sync(db_session, google, seeded.location_id)
    await _make_due(db_session, seeded.location_id)
    google.failures, google.refresh_should_fail = [GoogleAuthExpiredError("401")], True
    result = await _sync(db_session, google, seeded.location_id)
    assert result.status.value == "RECONNECT_REQUIRED"
    assert await _rows(db_session, seeded.location_id) == _days()  # nobody asked for a disconnect
    connected = select(GmbAccount.connected).where(GmbAccount.id == seeded.account_id)
    assert await db_session.scalar(connected) is False
    assert await _claim(db_session, seeded.location_id) is None

    await db_session.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(connected=True))
    assert await _claim(db_session, seeded.location_id) is not None  # at once, not the next day


# ------------------------------------------------------------------------------------------------ claims and owner
async def test_a_location_is_claimed_once_until_the_claim_runs_out(db_session):
    seeded = await seed_location(db_session)
    now = datetime.now(timezone.utc)
    first = await _claim(db_session, seeded.location_id, now=now)
    assert first is not None and await _claim(db_session, seeded.location_id, now=now) is None
    second = await _claim(db_session, seeded.location_id, now=now + timedelta(seconds=601))
    assert second not in (None, first)
    # The first worker comes back too late: it saves nothing.
    result = await _service(db_session, PerformanceGoogle({CALLS: _days()})).sync(seeded.location_id, claim_token=first)
    assert (result.saved, result.reason) == (False, "claim_lost")
    assert await _rows(db_session, seeded.location_id) == {}


@pytest.mark.parametrize("over", [{"enabled": False}, {"connected": False}, {"location_expires_in": timedelta(days=-1)}])
async def test_ineligible_locations_are_not_selected(db_session, over):
    seeded = await seed_location(db_session, **over)
    assert await _claim(db_session, seeded.location_id) is None


async def test_restricted_owners_are_left_out(db_session):
    seeded = await seed_location(db_session)
    claimed = await GmbPerformanceRepository(db_session).claim_due(
        now=datetime.now(timezone.utc), limit=1000, ttl_seconds=60, exclude_location_ids={seeded.location_id})
    assert seeded.location_id not in dict(claimed)


@pytest.mark.parametrize("change", [{"user_id": uuid.uuid4()}, {"connected": False}])
async def test_data_fetched_for_a_previous_owner_is_dropped(db_session, change):
    """The account moves or is disconnected while Google is answering."""
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})

    async def meanwhile():
        await db_session.execute(update(GmbAccount).where(GmbAccount.id == seeded.account_id).values(**change)
                                 .execution_options(synchronize_session=False))

    google.before_answer = meanwhile
    result = await _sync(db_session, google, seeded.location_id)
    assert (result.saved, result.reason) == (False, "account_changed")
    assert await _rows(db_session, seeded.location_id) == {}


async def test_a_disconnect_during_a_sync_leaves_nothing_behind(db_session):
    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    await _sync(db_session, google, seeded.location_id)
    await _make_due(db_session, seeded.location_id)
    token = await _claim(db_session, seeded.location_id)
    service = _service(db_session, google)
    google.before_answer = lambda: service._oauth.disconnect(user_id=seeded.owner_id, account_id=seeded.account_id)
    result = await service.sync(seeded.location_id, claim_token=token)
    assert not result.saved
    for model in (GmbPerformanceDaily, GmbPerformanceKeyword, GmbPerformanceSync):
        assert await _count(db_session, model, seeded.location_id) == 0


async def test_a_disconnect_deletes_only_that_accounts_data(db_session):
    mine, other = await seed_location(db_session), await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    for seeded in (mine, other):
        await _sync(db_session, google, seeded.location_id)
    await _service(db_session, google)._oauth.disconnect(user_id=mine.owner_id, account_id=mine.account_id)
    assert await _count(db_session, GmbPerformanceDaily, mine.location_id) == 0
    assert await _state(db_session, mine.location_id) is None
    assert await _count(db_session, GmbPerformanceDaily, other.location_id) == 5


async def test_a_new_owner_never_sees_the_previous_owners_figures(db_session):
    from app.services.ownership_transition import stop_previous_owner_work

    seeded, other = await seed_location(db_session), await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    for item in (seeded, other):
        await _sync(db_session, google, item.location_id)
    counts = await stop_previous_owner_work(db_session, account_id=seeded.account_id)
    assert counts["performance_rows_deleted"] == 6  # five days and the sync state
    assert await _count(db_session, GmbPerformanceDaily, seeded.location_id) == 0
    assert await _count(db_session, GmbPerformanceDaily, other.location_id) == 5


async def test_account_deletion_removes_the_temporary_copy(db_session):
    from app.services.admin_purge_service import AdminPurgeService
    from tests.test_admin_purge import FakeGoogle

    seeded, other = await seed_location(db_session), await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    google.keywords = {_months()[0]: [{"searchKeywordsCounts": [{"searchKeyword": "a", "insightsValue": {"value": "1"}}]}]}
    for item in (seeded, other):
        await _sync(db_session, google, item.location_id)
    result = await AdminPurgeService(session=db_session, google_client=FakeGoogle()).purge_user(seeded.owner_id)
    assert result["deleted"] == {"oauth_states": 0, "gmb_performance_daily": 5, "gmb_performance_keywords": 1,
                                 "gmb_performance_sync": 1, "gmb_event_outbox": 0}
    assert "gmb_performance_daily" not in result["retained"]["counts"]
    assert await _count(db_session, GmbPerformanceDaily, seeded.location_id) == 0
    assert await _count(db_session, GmbPerformanceDaily, other.location_id) == 5


# ------------------------------------------------------------------------------------------------------- expiry
async def test_expired_rows_are_hidden_at_once_and_then_deleted(db_session):
    seeded = await seed_location(db_session)
    repo = GmbPerformanceRepository(db_session)
    now = datetime.now(timezone.utc)
    day, month = now.date() - timedelta(days=3), now.date().replace(day=1)
    await repo.replace_daily(seeded.location_id, metrics=[CALLS], values={CALLS: {day: 5}}, fetched_at=now,
                             expires_at=now + timedelta(days=29))
    await repo.replace_keywords(seeded.location_id, month=month, keywords=[KeywordValue("salon", 5, None)],
                                fetched_at=now, expires_at=now + timedelta(days=29))
    ids = [seeded.location_id]

    async def visible(at):
        daily = await repo.daily_values(ids, metrics=[CALLS], date_from=day, date_to=day, now=at)
        return (bool(daily), bool(await repo.history(ids, now=at)), bool(await repo.keyword_months(ids, now=at)),
                bool(await repo.keywords(ids, months=[month], now=at)))

    assert await visible(now + timedelta(days=28)) == (True,) * 4
    assert await repo.delete_expired(now=now + timedelta(days=28)) == {
        "gmb_performance_daily": 0, "gmb_performance_keywords": 0}
    assert await visible(now + timedelta(days=29)) == (False,) * 4  # hidden although the sweep hasn't run
    counts = await repo.delete_expired(now=now + timedelta(days=29))
    assert counts["gmb_performance_daily"] >= 1 and counts["gmb_performance_keywords"] >= 1
    assert await _count(db_session, GmbPerformanceDaily, seeded.location_id) == 0


async def test_the_retention_worker_deletes_expired_data_even_with_analytics_off(db_session, monkeypatch):
    from contextlib import asynccontextmanager

    from app.workers import profile_retention_worker as worker

    seeded = await seed_location(db_session)
    now = datetime.now(timezone.utc)
    await GmbPerformanceRepository(db_session).replace_daily(
        seeded.location_id, metrics=[CALLS], values={CALLS: {now.date(): 5}}, fetched_at=now - timedelta(days=30),
        expires_at=now - timedelta(days=1))
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(
        google_review_total=5, google_review_average=4.5, google_review_totals_at=now - timedelta(days=30)))

    @asynccontextmanager
    async def scope():
        yield db_session

    monkeypatch.setattr(worker.database, "session_scope", scope)
    await worker.run_once(settings=_settings(gmb_analytics_enabled=False))
    assert await _count(db_session, GmbPerformanceDaily, seeded.location_id) == 0
    location = await db_session.scalar(select(GmbLocation).where(GmbLocation.id == seeded.location_id)
                                       .execution_options(populate_existing=True))
    assert (location.google_review_total, location.google_review_average, location.google_review_totals_at) == (None,) * 3
    assert location.google_location_resource is not None  # its other content isn't expired


async def test_review_totals_expire_with_the_other_google_content(db_session):
    seeded = await seed_location(db_session)
    now = datetime.now(timezone.utc)
    await db_session.execute(update(GmbLocation).where(GmbLocation.id == seeded.location_id).values(
        google_review_total=5, google_review_average=4.5, google_review_totals_at=now))
    db_session.expire_all()
    location = await GmbLocationRepository(db_session).get_by_id(seeded.location_id, now=now + timedelta(days=31))
    assert (location.google_review_total, location.google_review_average, location.google_review_totals_at) == (None,) * 3


# ------------------------------------------------------------------------------------------------------- worker
async def test_the_worker_does_nothing_while_the_flag_is_off(monkeypatch):
    from app.workers import performance_sync_worker as worker

    def refuse(*_args, **_kwargs):
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(worker.database, "session_scope", refuse)
    assert await worker.run_once(settings=_settings(gmb_analytics_enabled=False)) == 0


async def test_one_crash_does_not_stop_the_batch(monkeypatch):
    """Real, committed rows: the worker opens its own sessions, as in production."""
    from app.db.session import database
    from app.workers import performance_sync_worker as worker

    await database.dispose()
    google = PerformanceGoogle({CALLS: _days()})
    monkeypatch.setattr(worker, "google_client", google)
    seeded: list[SeededLocation] = []
    try:
        async with database.session_scope() as session:
            seeded = [await seed_location(session) for _ in range(3)]
        real = worker._sync_one

        async def crash_first(location_id, claim_token, *, settings):
            if location_id == seeded[0].location_id:
                raise RuntimeError("unexpected")
            await real(location_id, claim_token, settings=settings)

        monkeypatch.setattr(worker, "_sync_one", crash_first)
        assert await worker.run_once(settings=_settings(gmb_performance_batch_size=1000)) >= 3
        async with database.session_scope() as session:
            assert [await _count(session, GmbPerformanceDaily, s.location_id) for s in seeded] == [0, 5, 5]
            assert (await _state(session, seeded[0].location_id)).claimed_until is not None  # tried again later
        assert await worker.run_once(settings=_settings(gmb_performance_batch_size=1000)) == 0
    finally:
        async with database.session_scope() as session:
            for item in seeded:
                await session.execute(GmbLocation.__table__.delete().where(GmbLocation.id == item.location_id))
                await session.execute(GmbAccount.__table__.delete().where(GmbAccount.id == item.account_id))
        await database.dispose()


async def test_unknown_restriction_state_defers_the_whole_pass(monkeypatch):
    from contextlib import asynccontextmanager

    from app.workers import performance_sync_worker as worker

    @asynccontextmanager
    async def scope():
        yield None

    async def unknown(_session):
        return None

    monkeypatch.setattr(worker.database, "session_scope", scope)
    monkeypatch.setattr(worker, "restricted_scope", unknown)
    assert await worker.run_once(settings=_settings()) == 0


async def test_a_restricted_owner_gets_no_google_call_and_the_claim_is_released(db_session, monkeypatch):
    from contextlib import asynccontextmanager

    from app.workers import performance_sync_worker as worker

    seeded = await seed_location(db_session)
    google = PerformanceGoogle({CALLS: _days()})
    token = await _claim(db_session, seeded.location_id)

    @asynccontextmanager
    async def scope():
        yield db_session

    async def restricted(*_args, **_kwargs):
        return False

    monkeypatch.setattr(worker.database, "session_scope", scope)
    monkeypatch.setattr(worker, "owner_allows", restricted)
    monkeypatch.setattr(worker, "google_client", google)
    await worker._sync_one(seeded.location_id, token, settings=_settings())
    assert google.daily_calls == []
    assert (await _state(db_session, seeded.location_id)).claim_token is None


# ------------------------------------------------------------------------------------------------- review totals
async def _review_sync(db, seeded, pages, **over):
    from app.repositories.gmb_review_repository import GmbReviewRepository
    from app.services.review_sync_service import ReviewSyncService

    google = FakeGoogleBusinessProfileClient()
    queue = list(pages)

    async def list_reviews_page(**_kwargs):
        page = queue.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    google.list_reviews_page = list_reviews_page
    settings = _settings(gmb_review_sync_max_retries=0, **over)
    accounts, locations = GmbAccountRepository(db), GmbLocationRepository(db)
    service = ReviewSyncService(
        settings=settings, google_client=google, account_repo=accounts, location_repo=locations,
        review_repo=GmbReviewRepository(db),
        oauth_service=GmbOAuthService(settings=settings, oauth_state_repo=OAuthStateRepository(db),
                                      gmb_account_repo=accounts, google_client=google))
    location = await locations.get_by_id(seeded.location_id)
    await service.sync_location(location=location, account=await accounts.get_by_id(seeded.account_id))
    return location


def _review(i: int) -> dict:
    return {"name": f"accounts/1/locations/2/reviews/r{i}", "reviewId": f"r{i}", "starRating": "FIVE",
            "createTime": "2026-12-01T10:00:00Z"}


async def test_the_review_sync_keeps_googles_own_total(db_session):
    """F1: the walk stops at the page limit, the total does not."""
    seeded = await seed_location(db_session)
    pages = [{"reviews": [_review(i)], "totalReviewCount": 1073, "averageRating": 4.7, "nextPageToken": "n"}
             for i in range(2)]
    location = await _review_sync(db_session, seeded, pages, gmb_review_sync_max_pages=2)
    assert (location.google_review_total, location.google_review_average) == (1073, 4.7)
    assert location.google_review_totals_at == location.last_review_sync_at


@pytest.mark.parametrize(("page", "total", "average"), [
    ({}, 0, None),  # Google leaves out zeros
    ({"reviews": [_review(1)]}, None, None),
    ({"reviews": [_review(1)], "totalReviewCount": 1, "averageRating": 5}, 1, 5.0),
])
async def test_review_total_when_google_leaves_fields_out(db_session, page, total, average):
    location = await _review_sync(db_session, await seed_location(db_session), [page])
    assert (location.google_review_total, location.google_review_average) == (total, average)


async def test_a_failed_review_sync_keeps_the_last_total(db_session):
    seeded = await seed_location(db_session)
    await _review_sync(db_session, seeded, [{"reviews": [_review(1)], "totalReviewCount": 9, "averageRating": 4.0}])
    location = await _review_sync(db_session, seeded, [ExternalServiceException("503")])
    assert (location.google_review_total, location.google_review_average) == (9, 4.0)
