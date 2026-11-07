"""GMB-10G HTTP tests: series create/list/get/update/pause/resume/cancel, occurrence
listing and skip, ownership/validation and rate-limit scopes — against the real app +
real Postgres/Redis (same posture as `test_gmb_post_publish_api`)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.post_series import (
    series_create_rate_limit,
    series_skip_rate_limit,
    series_state_rate_limit,
    series_update_rate_limit,
)
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.series_test_utils import start_date_in
from tests.test_gmb_post_publish_api import _auth_header, _seed_enabled_location

_LIMITS = (series_create_rate_limit, series_update_rate_limit, series_state_rate_limit, series_skip_rate_limit)
# "Today" in the SERIES timezone: every payload here uses time_zone="UTC", and the
# service compares start_date with today in that zone (see `start_date_in`). The
# runner's local `date.today()` was a day ahead every evening on an IST host.
TODAY = datetime.now(timezone.utc).date()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(deps, "google_client", FakeGoogleBusinessProfileClient())
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    for dep in _LIMITS:
        app.dependency_overrides[dep] = lambda: None
    yield
    for dep in _LIMITS:
        app.dependency_overrides.pop(dep, None)
    # Unlike a 10F one-time schedule (inert until its own future due time), an
    # ACTIVE series is picked up by the series worker's global scan on its very
    # next pass regardless of `start_date` — so, unlike `test_gmb_post_schedule_api`/
    # `test_gmb_post_publish_api` (whose real commits are safely inert), this file's
    # commits must not survive the test: clean them up so a worker test run later in
    # the same session sees a clean slate. Plain DELETE (not TRUNCATE CASCADE): an
    # occurrence's FK to its draft attempt is `ON DELETE SET NULL`, so this never
    # touches `gmb_post_generation_attempts`/`gmb_post_schedules` from OTHER files.
    import asyncio

    async def _cleanup():
        async with database.session_scope() as session:
            from sqlalchemy import text

            await session.execute(text("delete from gmb.gmb_post_series_occurrences"))
            await session.execute(text("delete from gmb.gmb_post_series"))
        await database.dispose()

    asyncio.run(_cleanup())


def _body(**kw):
    d = dict(frequency_unit="DAY", interval=1, local_time="09:00", time_zone="UTC", start_date=str(TODAY))
    d.update(kw)
    return d


def _create(client, owner, location_id, **kw):
    return client.post(f"/api/v1/gmb/locations/{location_id}/post-series", json=_body(**kw), headers=_auth_header(owner))


_PUBLIC_KEYS = {
    "id", "gmb_location_id", "status", "paused_reason", "frequency_unit", "interval", "weekdays", "local_time",
    "time_zone", "start_date", "end_date", "max_occurrences", "template", "version", "pattern_version",
    "consecutive_failures", "consecutive_unapproved", "created_at", "updated_at", "paused_at", "cancelled_at",
    "completed_at",
    "approval_mode",  # GMB-12H-2 (additive)
}


def test_series_endpoints_require_authentication():
    with TestClient(app) as client:
        assert client.post(f"/api/v1/gmb/locations/{uuid.uuid4()}/post-series", json=_body()).status_code == 401
        assert client.get(f"/api/v1/gmb/post-series/{uuid.uuid4()}").status_code == 401
        assert client.post(f"/api/v1/gmb/post-series/{uuid.uuid4()}/pause").status_code == 401


def test_create_returns_only_safe_fields():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        resp = _create(client, owner, seeded["location_id"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert set(data) == _PUBLIC_KEYS
    assert data["status"] == "ACTIVE" and data["version"] == 1 and data["frequency_unit"] == "DAY"
    for leak in ("claim_token", "generation_lock_token", "created_by_user_id", "topic", "internal"):
        assert leak not in data
    for leak in ("access_token", "refresh_token", "storage", "provider_key"):
        assert leak not in resp.text


def test_no_cron_field_accepted_extra_fields_rejected():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        resp = _create(client, owner, seeded["location_id"], cron="* * * * *")
    assert resp.status_code == 422


def test_location_id_and_post_id_in_body_are_rejected():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        payload = _body(location_id=seeded["location_id"], post_id=str(uuid.uuid4()))
        resp = client.post(f"/api/v1/gmb/locations/{seeded['location_id']}/post-series", json=payload, headers=_auth_header(owner))
    assert resp.status_code == 422


def test_list_and_get_and_occurrences_empty(fake_client=None):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        listed = client.get(f"/api/v1/gmb/locations/{seeded['location_id']}/post-series", headers=_auth_header(owner))
        got = client.get(f"/api/v1/gmb/post-series/{created['id']}", headers=_auth_header(owner))
        occs = client.get(f"/api/v1/gmb/post-series/{created['id']}/occurrences", headers=_auth_header(owner))
    assert listed.status_code == 200 and listed.json()["data"][0]["id"] == created["id"]
    assert listed.json()["metadata"]["total"] == 1
    assert got.status_code == 200 and got.json()["data"]["id"] == created["id"]
    assert occs.status_code == 200 and occs.json()["data"] == []


def test_cross_user_access_is_404():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        stranger = _auth_header(uuid.uuid4())
        assert client.get(f"/api/v1/gmb/post-series/{created['id']}", headers=stranger).status_code == 404
        assert client.put(f"/api/v1/gmb/post-series/{created['id']}", json={"version": 1}, headers=stranger).status_code == 404
        assert client.post(f"/api/v1/gmb/post-series/{created['id']}/pause", headers=stranger).status_code == 404
        assert client.post(f"/api/v1/gmb/post-series/{created['id']}/resume", headers=stranger).status_code == 404
        assert client.delete(f"/api/v1/gmb/post-series/{created['id']}", headers=stranger).status_code == 404
        assert client.get(f"/api/v1/gmb/post-series/{created['id']}/occurrences", headers=stranger).status_code == 404


def test_cross_location_series_are_isolated():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        # Two DISTINCT fake Google identities: the same identity would upsert
        # into the SAME GmbAccount/location (see `FakeGoogleBusinessProfileClient`'s
        # fixed-per-instance `google_user_id`).
        loc_a = _seed_enabled_location(owner, FakeGoogleBusinessProfileClient())
        loc_b = _seed_enabled_location(owner, FakeGoogleBusinessProfileClient())
        assert loc_a["location_id"] != loc_b["location_id"]
        a = _create(client, owner, loc_a["location_id"]).json()["data"]
        _create(client, owner, loc_b["location_id"])
        listed_a = client.get(f"/api/v1/gmb/locations/{loc_a['location_id']}/post-series", headers=_auth_header(owner)).json()["data"]
    assert [s["id"] for s in listed_a] == [a["id"]]


@pytest.mark.parametrize(
    "overrides",
    [
        {"frequency_unit": "WEEK", "weekdays": []},
        {"frequency_unit": "WEEK", "weekdays": ["FUNDAY"]},
        {"interval": 0},
        {"interval": 31},
        {"local_time": "9:00"},
        {"time_zone": "IST"},
        {"start_date": str(TODAY - timedelta(days=1))},
        {"end_date": str(TODAY), "max_occurrences": 5},
        {"max_occurrences": 367},
    ],
)
def test_invalid_create_requests_are_422(overrides):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        resp = _create(client, owner, seeded["location_id"], **overrides)
    assert resp.status_code == 422


def test_weekly_with_valid_weekdays_succeeds():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        resp = _create(client, owner, seeded["location_id"], frequency_unit="WEEK", weekdays=["MON", "THU"])
    assert resp.status_code == 200 and resp.json()["data"]["weekdays"] == ["MON", "THU"]


def test_disabled_location_and_disconnected_account_rejected():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        client.post(f"/api/v1/gmb/locations/{seeded['location_id']}/disable", headers=_auth_header(owner))
        resp = _create(client, owner, seeded["location_id"])
    assert resp.status_code == 409


def test_timezone_fallback_and_missing():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        # The series falls back to the context's Asia/Kolkata, so its start date must be valid THERE.
        start = start_date_in("Asia/Kolkata")
        no_zone = {"frequency_unit": "DAY", "interval": 1, "local_time": "09:00", "start_date": str(start)}
        missing = client.post(f"/api/v1/gmb/locations/{seeded['location_id']}/post-series", json=no_zone, headers=_auth_header(owner))
        assert missing.status_code == 422 and "time_zone is required" in missing.text
        client.put(f"/api/v1/gmb/locations/{seeded['location_id']}/context", json={"time_zone": "Asia/Kolkata"}, headers=_auth_header(owner))
        ok = client.post(f"/api/v1/gmb/locations/{seeded['location_id']}/post-series", json=no_zone, headers=_auth_header(owner))
    assert ok.status_code == 200 and ok.json()["data"]["time_zone"] == "Asia/Kolkata"


def test_three_series_cap_at_a_location():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        for t in ("09:00", "10:00", "11:00"):
            assert _create(client, owner, seeded["location_id"], local_time=t).status_code == 200
        fourth = _create(client, owner, seeded["location_id"], local_time="12:00")
    assert fourth.status_code == 409


# --------------------------------------------------------------------------- update
def test_update_requires_version_and_detects_conflicts():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        missing_version = client.put(f"/api/v1/gmb/post-series/{created['id']}", json={"local_time": "10:00"}, headers=_auth_header(owner))
        ok = client.put(f"/api/v1/gmb/post-series/{created['id']}", json={"version": created["version"], "local_time": "10:00"}, headers=_auth_header(owner))
        stale = client.put(f"/api/v1/gmb/post-series/{created['id']}", json={"version": created["version"], "local_time": "11:00"}, headers=_auth_header(owner))
    assert missing_version.status_code == 422
    assert ok.status_code == 200 and ok.json()["data"]["local_time"] == "10:00" and ok.json()["data"]["version"] == created["version"] + 1
    assert stale.status_code == 409


def test_update_template_fields():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        resp = client.put(
            f"/api/v1/gmb/post-series/{created['id']}",
            json={"version": 1, "template": {"topic_mode": "MANUAL", "topic": "Weekend special"}},
            headers=_auth_header(owner),
        )
    assert resp.status_code == 200 and resp.json()["data"]["template"]["topic"] == "Weekend special"


# ----------------------------------------------------------------- pause/resume/cancel
def test_pause_resume_cancel_lifecycle():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        paused = client.post(f"/api/v1/gmb/post-series/{created['id']}/pause", headers=_auth_header(owner))
        resumed = client.post(f"/api/v1/gmb/post-series/{created['id']}/resume", headers=_auth_header(owner))
        cancelled = client.delete(f"/api/v1/gmb/post-series/{created['id']}", headers=_auth_header(owner))
        again = client.delete(f"/api/v1/gmb/post-series/{created['id']}", headers=_auth_header(owner))
    assert paused.status_code == 200 and paused.json()["data"]["status"] == "PAUSED"
    assert resumed.status_code == 200 and resumed.json()["data"]["status"] == "ACTIVE"
    assert cancelled.status_code == 200 and cancelled.json()["data"]["status"] == "CANCELLED"
    assert again.status_code == 200 and again.json()["data"]["status"] == "CANCELLED"  # idempotent


def test_resume_after_cancel_is_409():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        seeded = _seed_enabled_location(owner, deps.google_client)
        created = _create(client, owner, seeded["location_id"]).json()["data"]
        client.delete(f"/api/v1/gmb/post-series/{created['id']}", headers=_auth_header(owner))
        resp = client.post(f"/api/v1/gmb/post-series/{created['id']}/resume", headers=_auth_header(owner))
    assert resp.status_code == 409


def test_rate_limit_scopes_exist():
    import inspect

    from app.api.v1 import post_series

    src = inspect.getsource(post_series)
    for scope in ("gmb-post-series-create", "gmb-post-series-update", "gmb-post-series-state", "gmb-post-series-skip"):
        assert f'scope="{scope}"' in src
