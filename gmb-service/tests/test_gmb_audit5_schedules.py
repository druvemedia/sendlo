"""GMB-AUDIT-5 recurring audits, against the real app + real Postgres/Redis. No real Google or AI call: scheduled
runs are executed only where a test explicitly runs the worker with the fake Google client + template AI.

Covers: slot arithmetic (weekly / fortnightly / 4-weekly, DST gap + overlap, server-zone independence); options
+ usage estimate; feature flag off (API refuses, worker queues nothing); validation; one schedule per location +
per-user cap; cross-tenant isolation; idempotent triggering (re-runs, concurrent workers, slot uniqueness);
missed slots are not replayed; a running manual audit skips the slot; disconnected account / expired location
content / location gone -> paused, never a retry loop; pause + cancel withdraw a not-yet-started run, never a
claimed one, and stop further runs; pause/trigger races; outcome bookkeeping + circuit breaker; an older run
finishing late never overwrites a newer one; privacy-safe logs."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import app.api.deps as deps
import app.api.v1.audit_center as center_api
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_schedule import GmbAuditSchedule
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_audit_repository import GmbAuditRepository, ScheduleSlotTaken
from app.services.audit.schedule_slots import next_slot, runs_per_month
from app.services.gmb_audit_schedule_service import trigger_due_schedule
from app.workers import gmb_audit_worker
from tests.test_gmb_audit_api import API, _auth_header, _cleanup, _client, _env, _run_worker, _seed, _sql_in  # noqa: F401

UTC = timezone.utc
ON = get_settings().model_copy(update={"gmb_audit_ai_provider": "template", "gmb_audit_schedules_enabled": True})
BODY = {"interval_weeks": 1, "weekday": "MON", "local_time": "09:00", "time_zone": "Asia/Kolkata"}
_LIMITS = ("schedule_create_rate_limit", "schedule_update_rate_limit", "schedule_state_rate_limit")


@pytest.fixture(autouse=True)
def _schedule_env(_env, monkeypatch):  # noqa: F811 - the imported pytest fixture
    monkeypatch.setattr(deps, "settings", ON)
    for name in _LIMITS:
        app.dependency_overrides[getattr(center_api, name)] = lambda: None
    yield
    for name in _LIMITS:
        app.dependency_overrides.pop(getattr(center_api, name), None)


def _create(client, owner, loc, **over):
    return client.post(f"{API}/locations/{loc}/audit-schedule", json={**BODY, **over}, headers=_auth_header(owner))


def _make_due(client, schedule_id: str, minutes_ago: int = 1) -> datetime:
    slot = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).replace(microsecond=0)
    _sql_in(client, update(GmbAuditSchedule).where(GmbAuditSchedule.id == uuid.UUID(schedule_id)).values(next_run_at=slot))
    return slot


def _schedules_pass(client, settings=ON) -> int:
    return client.portal.call(lambda: gmb_audit_worker.run_schedules(settings=settings))


def _followups(client) -> int:
    return client.portal.call(lambda: gmb_audit_worker.run_followups(settings=ON))


def _audits(client, loc: str) -> list[GmbAudit]:
    async def _impl():
        async with database.session_scope() as session:
            return list(await session.scalars(select(GmbAudit).where(GmbAudit.gmb_location_id == uuid.UUID(loc))
                                              .order_by(GmbAudit.created_at)))

    return client.portal.call(_impl)


def _get(client, owner, sid) -> dict:
    return client.get(f"{API}/audit-schedules/{sid}", headers=_auth_header(owner)).json()["data"]


# ====================================================================== slot arithmetic
def _slot(after: datetime, **kw):
    p = {"interval_weeks": 1, "weekday": 0, "local_time": "09:00", "time_zone": "Asia/Kolkata", "anchor_date": date(2026, 10, 12)}
    p.update(kw)
    return next_slot(after_utc=after, **p)


def test_slots_weekly_fortnightly_and_four_weekly_in_the_schedule_zone():
    after = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)  # Sunday
    s = _slot(after)
    assert s.local == "2026-10-12T09:00" and s.instant_utc == datetime(2026, 10, 12, 3, 30, tzinfo=UTC)
    assert _slot(s.instant_utc).local == "2026-10-19T09:00"  # strictly after
    assert _slot(s.instant_utc, interval_weeks=2).local == "2026-10-26T09:00"
    assert _slot(s.instant_utc, interval_weeks=4).local == "2026-11-09T09:00"
    assert runs_per_month(1) == 4.3 and runs_per_month(2) == 2.1 and runs_per_month(4) == 1.1


def test_slots_follow_dst_rules_and_never_the_server_zone(monkeypatch):
    ny = {"time_zone": "America/New_York", "weekday": 6, "anchor_date": date(2027, 3, 1)}
    gap = _slot(datetime(2027, 3, 13, 12, 0, tzinfo=UTC), local_time="02:30", **ny)  # 14 Mar 2027 02:30 does not exist
    assert gap.local == "2027-03-14T03:30" and gap.dst_adjusted and gap.utc_offset == "-04:00"
    overlap = _slot(datetime(2027, 11, 6, 12, 0, tzinfo=UTC), local_time="01:30", **ny)  # 7 Nov 01:30 happens twice
    assert overlap.instant_utc == datetime(2027, 11, 7, 5, 30, tzinfo=UTC) and overlap.utc_offset == "-04:00"
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    time.tzset()
    try:
        assert _slot(datetime(2026, 10, 11, 12, 0, tzinfo=UTC)).instant_utc == datetime(2026, 10, 12, 3, 30, tzinfo=UTC)
    finally:
        monkeypatch.setenv("TZ", os.environ.get("TZ_ORIGINAL", "UTC"))
        time.tzset()


# ============================================================ options, flag, validation
def test_options_flag_off_and_validation(monkeypatch):
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            assert client.get(f"{API}/audit-schedules/options").status_code == 401
            opts = client.get(f"{API}/audit-schedules/options", headers=_auth_header(owner)).json()["data"]
            assert opts["schedules_enabled"] and opts["uses_ai"] is False and opts["weekdays"][0] == "MON"
            assert [i["interval_weeks"] for i in opts["intervals"]] == [1, 2, 4]
            for bad in ({"interval_weeks": 3}, {"interval_weeks": 0}, {"weekday": "MONDAY"}, {"local_time": "9:00"},
                        {"local_time": "24:00"}, {"time_zone": "IST"}, {"time_zone": "+05:30"}, {"user_id": str(uuid.uuid4())}):
                assert _create(client, owner, loc, **bad).status_code == 422, bad
            assert client.get(f"{API}/locations/{loc}/audit-schedule", headers=_auth_header(owner)).json()["data"] is None

            monkeypatch.setattr(deps, "settings", ON.model_copy(update={"gmb_audit_schedules_enabled": False}))
            r = _create(client, owner, loc)
            assert r.status_code == 409 and r.json()["errors"][0]["code"] == "SCHEDULES_DISABLED"
    finally:
        _cleanup(loc)


def test_flag_off_means_the_worker_queues_nothing():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            _make_due(client, sid)
            assert _schedules_pass(client, ON.model_copy(update={"gmb_audit_schedules_enabled": False})) == 0
            assert _audits(client, loc) == []
    finally:
        _cleanup(loc)


# ================================================================ create / limits / tenancy
def test_create_one_per_location_user_cap_and_isolation(monkeypatch):
    owner, intruder, g, g2 = uuid.uuid4(), uuid.uuid4(), _client(), _client()
    loc = _seed(owner, g)
    loc2 = _seed(owner, g2)
    try:
        with TestClient(app) as client:
            r = _create(client, owner, loc)
            assert r.status_code == 201
            s = r.json()["data"]
            assert s["status"] == "ACTIVE" and s["weekday"] == "MON" and s["next_run_local"].endswith("T09:00")
            assert datetime.fromisoformat(s["next_run_at"]) > datetime.now(UTC) and s["next_run_utc_offset"] == "+05:30"
            assert s["usage"] == {"estimated_runs_per_month": 4.3, "uses_ai": False} and s["last_run_status"] is None
            dup = _create(client, owner, loc)
            assert dup.status_code == 409 and dup.json()["errors"][0]["code"] == "SCHEDULE_EXISTS"
            monkeypatch.setattr(deps, "settings", ON.model_copy(update={"gmb_audit_schedule_max_per_user": 1}))
            cap = _create(client, owner, loc2)
            assert cap.status_code == 409 and cap.json()["errors"][0]["code"] == "SCHEDULE_LIMIT_REACHED"
            monkeypatch.setattr(deps, "settings", ON)

            sid = s["id"]
            h = _auth_header(intruder)
            assert client.get(f"{API}/audit-schedules/{sid}", headers=h).status_code == 404
            assert client.get(f"{API}/locations/{loc}/audit-schedule", headers=h).status_code == 404
            assert _create(client, intruder, loc).status_code == 404
            assert client.put(f"{API}/audit-schedules/{sid}", json=BODY, headers=h).status_code == 404
            assert client.post(f"{API}/audit-schedules/{sid}/pause", headers=h).status_code == 404
            assert client.delete(f"{API}/audit-schedules/{sid}", headers=h).status_code == 404
            assert _get(client, owner, sid)["status"] == "ACTIVE"
    finally:
        _cleanup(loc)
        _cleanup(loc2)


def test_update_recomputes_next_run_and_checks_version():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            s = _create(client, owner, loc).json()["data"]
            r = client.put(f"{API}/audit-schedules/{s['id']}", headers=_auth_header(owner),
                           json={"interval_weeks": 2, "weekday": "WED", "local_time": "18:15", "time_zone": "Europe/London",
                                 "expected_version": s["version"]})
            u = r.json()["data"]
            assert r.status_code == 200 and u["interval_weeks"] == 2 and u["weekday"] == "WED"
            assert u["next_run_local"].endswith("T18:15") and u["usage"]["estimated_runs_per_month"] == 2.1
            stale = client.put(f"{API}/audit-schedules/{s['id']}", headers=_auth_header(owner),
                               json={**BODY, "expected_version": s["version"]})
            assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "VERSION_CONFLICT"
    finally:
        _cleanup(loc)


# ============================================================================ triggering
def test_trigger_is_idempotent_under_reruns_and_concurrent_workers_and_skips_missed_slots():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            slot = _make_due(client, sid, minutes_ago=60 * 24 * 21)  # three weeks overdue (worker was down)

            async def _race():
                return await asyncio.gather(*(gmb_audit_worker.run_schedules(settings=ON) for _ in range(4)))

            client.portal.call(_race)
            audits = _audits(client, loc)
            assert len(audits) == 1  # one run for the overdue slot; missed slots are not replayed
            a = audits[0]
            assert a.status == "QUEUED" and str(a.schedule_id) == sid and a.scheduled_for == slot
            s = _get(client, owner, sid)
            assert datetime.fromisoformat(s["next_run_at"]) > datetime.now(UTC)
            assert s["last_run_status"] == "QUEUED" and s["last_audit_id"] == str(a.id) and s["runs_queued"] == 1
            assert _schedules_pass(client) == 0 and len(_audits(client, loc)) == 1  # nothing due any more

            # Defence in depth: the slot is unique on gmb_audits.
            async def _dup():
                async with database.session_scope() as session:
                    await GmbAuditRepository(session).insert(user_id=owner, location_id=uuid.UUID(loc), engine_version="1",
                                                             catalog_version="1", schedule_id=uuid.UUID(sid), scheduled_for=slot)

            _sql_in(client, update(GmbAudit).where(GmbAudit.id == a.id).values(status="COMPLETED"))
            with pytest.raises(ScheduleSlotTaken):
                client.portal.call(_dup)
            # The audit runs through the ordinary pipeline and is labelled as scheduled.
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == a.id).values(status="QUEUED"))
            assert _run_worker(client, g, str(a.id)) == "partial"
            item = client.get(f"{API}/audits", params={"location_id": loc}, headers=_auth_header(owner)).json()["data"][0]
            assert item["triggered_by"] == "SCHEDULE"
            _followups(client)
            s = _get(client, owner, sid)
            assert s["last_run_status"] == "PARTIAL" and s["consecutive_failures"] == 0
            # A completed run is never re-created by later passes.
            assert _schedules_pass(client) == 0 and len(_audits(client, loc)) == 1
    finally:
        _cleanup(loc)


def test_two_workers_on_the_same_due_schedule_queue_exactly_one_audit():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = uuid.UUID(_create(client, owner, loc).json()["data"]["id"])
            _make_due(client, str(sid))

            async def _one():
                async with database.session_scope() as session:
                    return await trigger_due_schedule(session, ON, sid)

            async def _race():
                return await asyncio.gather(_one(), _one(), _one())

            outcomes = client.portal.call(_race)
            assert sorted(outcomes) == ["not_due", "not_due", "queued"] and len(_audits(client, loc)) == 1
    finally:
        _cleanup(loc)


def test_a_running_manual_audit_skips_the_slot():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            manual = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            _make_due(client, sid)
            _schedules_pass(client)
            assert [str(a.id) for a in _audits(client, loc)] == [manual]
            s = _get(client, owner, sid)
            assert s["last_run_status"] == "SKIPPED" and s["last_run_reason"] == "audit_already_running"
            assert s["status"] == "ACTIVE" and datetime.fromisoformat(s["next_run_at"]) > datetime.now(UTC)
    finally:
        _cleanup(loc)


@pytest.mark.parametrize("breakage, reason", [
    ("disconnected", "ACCOUNT_DISCONNECTED"), ("content_expired", "LOCATION_CONTENT_EXPIRED")])
def test_ineligible_location_pauses_instead_of_retrying(breakage, reason):
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            _make_due(client, sid)
            if breakage == "disconnected":
                async def _disc():
                    async with database.session_scope() as session:
                        l = await session.get(GmbLocation, uuid.UUID(loc))
                        await session.execute(update(GmbAccount).where(GmbAccount.id == l.gmb_account_id).values(connected=False))

                client.portal.call(_disc)
            else:
                _sql_in(client, update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc))
                        .values(google_content_expires_at=datetime.now(UTC) - timedelta(minutes=1)))
            _schedules_pass(client)
            s = _get(client, owner, sid)
            assert s["status"] == "PAUSED" and s["paused_reason"] == reason and s["next_run_at"] is None
            assert s["last_run_status"] == "SKIPPED" and _audits(client, loc) == []
            assert _schedules_pass(client) == 0  # paused: no retry loop
            r = client.post(f"{API}/audit-schedules/{sid}/resume", headers=_auth_header(owner))
            assert r.status_code == 409 and r.json()["errors"][0]["code"] == reason
    finally:
        _cleanup(loc)


# ======================================================================== pause / cancel
def test_pause_and_cancel_withdraw_a_queued_run_but_never_a_claimed_one():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            h = _auth_header(owner)
            # Trigger committed first, then pause: the not-yet-started run is withdrawn.
            _make_due(client, sid)
            _schedules_pass(client)
            assert len(_audits(client, loc)) == 1
            p = client.post(f"{API}/audit-schedules/{sid}/pause", headers=h).json()["data"]
            assert p["status"] == "PAUSED" and p["paused_reason"] == "OWNER" and p["next_run_at"] is None
            assert p["last_run_status"] == "WITHDRAWN" and _audits(client, loc) == []
            assert client.post(f"{API}/audit-schedules/{sid}/pause", headers=h).json()["data"]["status"] == "PAUSED"  # idempotent
            # Pause committed first, then a due pass: nothing is queued.
            _sql_in(client, update(GmbAuditSchedule).where(GmbAuditSchedule.id == uuid.UUID(sid))
                    .values(next_run_at=datetime.now(UTC) - timedelta(minutes=1)))
            assert _schedules_pass(client) == 0 and _audits(client, loc) == []

            resumed = client.post(f"{API}/audit-schedules/{sid}/resume", headers=h).json()["data"]
            assert resumed["status"] == "ACTIVE" and resumed["paused_reason"] is None
            # A run the audit worker already CLAIMED is not withdrawn by cancel; it finishes normally.
            _make_due(client, sid)
            _schedules_pass(client)
            claimed = _audits(client, loc)[0]
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == claimed.id).values(status="COLLECTING"))
            c = client.delete(f"{API}/audit-schedules/{sid}", headers=h).json()["data"]
            assert c["status"] == "CANCELLED" and c["next_run_at"] is None and c["cancelled_at"]
            assert [a.status for a in _audits(client, loc)] == ["COLLECTING"]
            # Cancelled is terminal: no runs, no edits, no resume; a NEW schedule may be created.
            _sql_in(client, update(GmbAuditSchedule).where(GmbAuditSchedule.id == uuid.UUID(sid))
                    .values(next_run_at=datetime.now(UTC) - timedelta(minutes=1)))
            assert _schedules_pass(client) == 0
            assert client.put(f"{API}/audit-schedules/{sid}", json=BODY, headers=h).json()["errors"][0]["code"] == "SCHEDULE_CANCELLED"
            assert client.post(f"{API}/audit-schedules/{sid}/resume", headers=h).json()["errors"][0]["code"] == "INVALID_SCHEDULE_STATE"
            assert client.get(f"{API}/locations/{loc}/audit-schedule", headers=h).json()["data"] is None
            assert _create(client, owner, loc).status_code == 201
    finally:
        _cleanup(loc)


def test_pause_waits_for_a_worker_that_holds_the_row_then_withdraws_its_run():
    """The worker has the schedule row locked (mid-trigger) when the owner pauses: the pause blocks until the
    worker commits, then withdraws the run that was just queued — no run survives the pause."""
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = uuid.UUID(_create(client, owner, loc).json()["data"]["id"])
            _make_due(client, str(sid))
            h = _auth_header(owner)

            async def _worker_then_pause():
                gate = asyncio.Event()

                async def _worker():
                    async with database.session_scope() as session:
                        assert await trigger_due_schedule(session, ON, sid) == "queued"
                        gate.set()
                        await asyncio.sleep(0.5)  # still holding the row lock (uncommitted)

                async def _pause():
                    await gate.wait()
                    from app.api.deps import get_audit_schedule_service

                    async with database.session_scope() as session:
                        return (await get_audit_schedule_service(session).pause(user_id=owner, schedule_id=sid)).status

                _, status = await asyncio.gather(_worker(), _pause())
                return status

            assert client.portal.call(_worker_then_pause) == "PAUSED"
            assert _audits(client, loc) == []
            assert _get(client, owner, str(sid))["last_run_status"] == "WITHDRAWN"
            assert client.get(f"{API}/audits", params={"location_id": loc}, headers=h).json()["data"] == []
    finally:
        _cleanup(loc)


# ============================================================ outcomes + circuit breaker
def _finish(client, audit: GmbAudit, status: str, reason: str | None = None):
    _sql_in(client, update(GmbAudit).where(GmbAudit.id == audit.id).values(
        status=status, failure_reason=reason, completed_at=datetime.now(UTC),
        result_expires_at=datetime.now(UTC) + timedelta(days=30), findings=[] if status != "FAILED" else None))


def test_consecutive_failures_trip_the_breaker_and_auth_failures_pause_at_once():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            for i in range(3):
                _make_due(client, sid, minutes_ago=10 - i)  # distinct slots (a slot is unique per schedule)
                _schedules_pass(client)
                run = [a for a in _audits(client, loc) if a.status == "QUEUED"][0]
                _finish(client, run, "FAILED", "no_google_data")
                _followups(client)
                s = _get(client, owner, sid)
                assert s["consecutive_failures"] == i + 1 and s["last_run_status"] == "FAILED"
                assert s["last_run_reason"] == "no_google_data"
            assert s["status"] == "PAUSED" and s["paused_reason"] == "CONSECUTIVE_FAILURES"
            assert len(_audits(client, loc)) == 3  # bounded: exactly threshold runs, then nothing
            _make_due(client, sid)
            assert _schedules_pass(client) == 0

            resumed = client.post(f"{API}/audit-schedules/{sid}/resume", headers=_auth_header(owner)).json()["data"]
            assert resumed["status"] == "ACTIVE" and resumed["consecutive_failures"] == 0
            _make_due(client, sid)
            _schedules_pass(client)
            run = [a for a in _audits(client, loc) if a.status == "QUEUED"][0]
            _finish(client, run, "FAILED", "google_auth_failed")
            _followups(client)
            s = _get(client, owner, sid)
            assert s["status"] == "PAUSED" and s["paused_reason"] == "ACCOUNT_DISCONNECTED"
    finally:
        _cleanup(loc)


def test_success_resets_failures_and_an_older_run_never_overwrites_a_newer_one():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            sid = _create(client, owner, loc).json()["data"]["id"]
            _make_due(client, sid, minutes_ago=20)
            _schedules_pass(client)
            old = _audits(client, loc)[0]
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == old.id).values(status="COLLECTING"))
            _sql_in(client, update(GmbAuditSchedule).where(GmbAuditSchedule.id == uuid.UUID(sid)).values(consecutive_failures=2))
            # The old run is still collecting; complete a newer, different run first.
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == old.id).values(status="PARTIAL", findings=[],
                    completed_at=datetime.now(UTC), result_expires_at=datetime.now(UTC) + timedelta(days=30)))
            _make_due(client, sid)
            _schedules_pass(client)
            new = [a for a in _audits(client, loc) if a.status == "QUEUED"][0]
            _finish(client, new, "COMPLETED")
            _followups(client)
            s = _get(client, owner, sid)
            assert s["last_audit_id"] == str(new.id) and s["last_run_status"] == "COMPLETED" and s["consecutive_failures"] == 0
    finally:
        _cleanup(loc)


# ================================================================================ logs
def test_schedule_logs_carry_no_google_identifiers_or_tokens(caplog):
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client, caplog.at_level(logging.INFO):
            sid = _create(client, owner, loc).json()["data"]["id"]
            _make_due(client, sid)
            _schedules_pass(client)
            run = _audits(client, loc)[0]
            _finish(client, run, "FAILED", "no_google_data")
            _followups(client)
            text = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records if r.name.startswith("gmb-service")
                            and ("schedule" in r.getMessage() or "followup" in r.getMessage()))
            assert "gmb_audit_schedule.triggered" in text and "gmb_audit.followup" in text
            assert "accounts/" not in text and "locations/" not in text and "access_token" not in text
    finally:
        _cleanup(loc)
