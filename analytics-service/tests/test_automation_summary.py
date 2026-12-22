"""Task 16: `GET /analytics/automation-summary` — comparison, UTC days, late data and what isn't known."""

import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.services.automation_summary_service import get_automation_summary
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.security import create_access_token

pytestmark = pytest.mark.asyncio
TODAY = date(2099, 12, 21)  # far ahead, so days other tests aggregated can't matter
YESTERDAY = TODAY - timedelta(days=1)


class Seed:
    def __init__(self, db):
        self.repo, self.user = DailyMetricsRepository(db), str(uuid.uuid4())

    async def aggregated(self, day=YESTERDAY):
        await self.repo.upsert_platform_metric(metric_date=day, metric_name="mrr", value=0)

    async def add(self, name, day, value, *, account="a", user=None, channel="instagram"):
        await self.repo.upsert_workspace_metric(workspace_id=user or self.user, metric_date=day, metric_name=name,
                                                value=value, channel=channel, channel_account_id=account)

    async def get(self, period="last_7_days", **kwargs):
        params = {"date_from": None, "date_to": None, "compare": "previous", "today": TODAY} | kwargs
        return await get_automation_summary(workspace_id=self.user, period=period, repo=self.repo, **params)


@pytest_asyncio.fixture
async def seed(db_session):
    return Seed(db_session)


async def test_counts_rates_and_change(seed):
    await seed.aggregated()
    await seed.add("followers_count", TODAY - timedelta(days=60), 10)
    await seed.add("automation_executions", YESTERDAY, 6)
    await seed.add("automation_executions", TODAY - timedelta(days=8), 3)
    await seed.add("workflow_completions", YESTERDAY, 3, account="")
    await seed.add("workflow_failures", YESTERDAY, 1, account="")
    data = await seed.get()
    runs = data["metrics"]["automations_run"]
    assert (runs.current, runs.previous, runs.change_pct, runs.source, runs.state) == (6, 3, 100.0, "instagram", "ok")
    assert runs.period.date_to == YESTERDAY == runs.data_through and runs.period.partial
    assert data["metrics"]["completion_rate"].current == 75
    assert data["metrics"]["messages_sent"].current == 0  # recorded, and none sent
    assert (data["time_zone"], data["last_activity_on"]) == ("UTC", YESTERDAY.isoformat())


async def test_nothing_recorded_yet_is_not_zero(seed):
    await seed.aggregated()
    data = await seed.get()
    assert {m.state for m in data["metrics"].values()} == {"not_synced_yet"}
    assert all(m.current is None and m.trend == [] for m in data["metrics"].values())
    assert data["recorded_since"] is None and data["last_activity_on"] is None


async def test_before_the_first_record_there_is_no_history(seed):
    await seed.aggregated()
    await seed.add("automation_executions", TODAY - timedelta(days=9), 4)
    await seed.add("automation_executions", YESTERDAY, 2)
    runs = (await seed.get())["metrics"]["automations_run"]
    assert (runs.current, runs.previous, runs.change_state) == (2, None, "not_enough_history")
    assert runs.compared_trend == []


async def test_recording_that_starts_within_the_period_is_partial(seed):
    await seed.aggregated()
    await seed.add("automation_executions", TODAY - timedelta(days=2), 4)
    assert (await seed.get())["metrics"]["automations_run"].state == "partial"


async def test_a_late_aggregation_shortens_both_sides(seed):
    """Yesterday isn't aggregated yet: it must not look like a day without activity."""
    through = TODAY - timedelta(days=2)
    data_repo = seed.repo
    await seed.aggregated(through)
    await seed.add("automation_executions", TODAY - timedelta(days=40), 1)
    await seed.add("automation_executions", through, 5)
    assert await data_repo.last_aggregated_day() == through
    data = await seed.get()
    runs = data["metrics"]["automations_run"]
    assert data["data_through"] == through.isoformat() and runs.note == "data_delay"
    assert runs.trend[-1].date == through
    assert len(runs.trend) == len(runs.compared_trend)


async def test_today_shows_the_last_finished_day(seed):
    await seed.aggregated()
    await seed.add("automation_executions", YESTERDAY, 5)
    runs = (await seed.get("today"))["metrics"]["automations_run"]
    assert (runs.note, runs.period.date_from, runs.current) == ("latest_available_day", YESTERDAY, 5)


async def test_followers_without_a_reading_are_empty_not_zero(seed):
    await seed.aggregated()
    await seed.add("automation_executions", TODAY - timedelta(days=60), 1)
    await seed.add("followers_count", TODAY - timedelta(days=9), 90)
    await seed.add("followers_count", TODAY - timedelta(days=3), 100)
    followers = (await seed.get())["metrics"]["followers"]
    assert (followers.current, followers.previous, followers.difference) == (100, 90, 10)
    assert [p.value for p in followers.trend].count(None) == len(followers.trend) - 1


async def test_followers_of_an_account_added_later_are_not_growth(seed):
    await seed.aggregated()
    await seed.add("followers_count", TODAY - timedelta(days=60), 80)
    await seed.add("followers_count", TODAY - timedelta(days=9), 90)
    await seed.add("followers_count", YESTERDAY, 100)
    await seed.add("followers_count", YESTERDAY, 5000, account="b")
    followers = (await seed.get())["metrics"]["followers"]
    assert (followers.current, followers.previous, followers.change_state) == (5100, None, "not_enough_history")


async def test_other_owners_and_channels_are_left_out(seed):
    await seed.aggregated()
    await seed.add("messages_sent", YESTERDAY, 2)
    await seed.add("messages_sent", YESTERDAY, 50, channel="whatsapp")
    await seed.add("messages_sent", YESTERDAY, 900, user=str(uuid.uuid4()))
    assert (await seed.get())["metrics"]["messages_sent"].current == 2


async def test_wrong_ranges(seed):
    await seed.aggregated()
    for kwargs in ({"period": "custom"}, {"period": "custom", "date_from": TODAY, "date_to": TODAY + timedelta(days=1)}):
        with pytest.raises(ValidationException):
            await seed.get(**kwargs)


async def test_over_http(db_session):
    s = get_settings()
    user = str(uuid.uuid4())
    token = create_access_token(subject=user, secret_key=s.jwt_secret_key, algorithm=s.jwt_algorithm,
                                session_id=str(uuid.uuid4()), issuer=s.jwt_issuer, audience=s.jwt_audience)
    # The endpoint uses the real date, and the last aggregated day is platform-wide: without this, days committed by
    # other tests (test_aggregation_worker) decide whether the period is shown. Rolled back with `db_session`.
    await Seed(db_session).aggregated(datetime.now(timezone.utc).date() - timedelta(days=1))
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/v1/analytics/automation-summary"
            headers = {"Authorization": f"Bearer {token}"}
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, params={"period": "ever"}, headers=headers)).status_code == 422
            response = await client.get(path, headers=headers)
    finally:
        app.dependency_overrides.pop(get_db)
    assert response.status_code == 200
    block = response.json()["data"]["metrics"]["automations_run"]
    assert block["state"] == "not_synced_yet" and block["current"] is None and set(block["period"]) >= {"from", "to"}
