"""GMB-AUDIT-5 Action Center, against the real app + real Postgres/Redis (fake Google client, template AI — no
real Google or AI call).

Covers: auth; actions raised once per audit by the worker follow-up (never by reads); matching by check_id across
audits (not text / finding position); STILL_DETECTED vs owner COMPLETED; VERIFIED_FIXED closes the episode and a
regression raises a new action; UNKNOWN changes nothing; an older audit never moves an action backwards; owner
status transitions (valid, invalid, idempotent, dismiss reasons, optimistic version); cross-tenant isolation
(other user, location moved to another account); retention (expiry hides + sweep deletes; expired source audit);
concurrent follow-ups never duplicate; FAILED audits raise nothing; views + pagination."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import app.api.v1.audit_center as center_api
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_action import GmbAuditAction
from app.models.gmb_location import GmbLocation
from app.workers import gmb_audit_worker
from tests.test_gmb_audit_api import API, _auth_header, _cleanup, _client, _env, _run_worker, _seed, _sql, _sql_in  # noqa: F401

NOW = datetime.now(timezone.utc)
SETTINGS = get_settings().model_copy(update={"gmb_audit_ai_provider": "template"})


@pytest.fixture(autouse=True)
def _center_env(_env):  # noqa: F811 - the imported pytest fixture
    app.dependency_overrides[center_api.action_update_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(center_api.action_update_rate_limit, None)


def F(check_id: str, outcome: str, *, finding_id: str = "F-001", severity: str = "HIGH", title: str | None = None) -> dict:
    return {"finding_id": finding_id, "check_id": check_id, "rule_version": "1", "outcome": outcome, "severity": severity,
            "impact_area": "PROFILE", "area": "PROFILE", "title": title or f"Check {check_id}",
            "recommendation": f"Fix {check_id}.", "confidence": 1.0, "source": ["Google Business Profile"],
            "sendlo_action": None, "created_at": NOW.isoformat()}


def _audit(client, *, owner: uuid.UUID, loc: str, findings: list[dict], minutes_ago: int, status: str = "COMPLETED",
           result_days: int = 30, failure_reason: str | None = None) -> str:
    audit_id = uuid.uuid4()
    done = NOW - timedelta(minutes=minutes_ago)
    row = dict(id=audit_id, user_id=owner, gmb_location_id=uuid.UUID(loc), status=status, engine_version="1.1.0",
               catalog_version="2026.10.2", created_at=done - timedelta(minutes=1), completed_at=done,
               result_expires_at=done + timedelta(days=result_days), failure_reason=failure_reason,
               findings=findings if status != "FAILED" else None)

    async def _impl():
        async with database.session_scope() as session:
            session.add(GmbAudit(**row))

    client.portal.call(_impl)
    return str(audit_id)


def _followups(client) -> int:
    return client.portal.call(lambda: gmb_audit_worker.run_followups(settings=SETTINGS))


def _actions(client, owner, **params) -> list[dict]:
    r = client.get(f"{API}/actions", params={"view": "all", **params}, headers=_auth_header(owner))
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _count_rows(client, loc: str) -> int:
    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GmbAuditAction).where(
                GmbAuditAction.gmb_location_id == uuid.UUID(loc)))

    return client.portal.call(_impl)


def _patch(client, owner, action_id, **body):
    return client.patch(f"{API}/actions/{action_id}", json=body, headers=_auth_header(owner))


# ================================================================================ auth
def test_action_endpoints_require_authentication():
    with TestClient(app) as client:
        assert client.get(f"{API}/actions").status_code == 401
        assert client.get(f"{API}/actions/summary").status_code == 401
        assert client.get(f"{API}/actions/{uuid.uuid4()}").status_code == 401
        assert client.patch(f"{API}/actions/{uuid.uuid4()}", json={"status": "COMPLETED"}).status_code == 401


# ================================================================= raising + matching
def test_real_audit_raises_actions_once_and_reads_never_create_more():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            _run_worker(client, g, audit_id)
            assert _count_rows(client, loc) == 0  # nothing until the follow-up runs
            assert _followups(client) >= 1
            findings = client.get(f"{API}/audits/{audit_id}/findings", headers=_auth_header(owner)).json()["data"]["findings"]
            expected = {f["check_id"] for f in findings if f["outcome"] in ("FAIL", "PARTIAL") and f["severity"] != "INFO"}
            rows = _actions(client, owner, location_id=loc, page_size=50)
            total = client.get(f"{API}/actions", params={"view": "all", "location_id": loc},
                               headers=_auth_header(owner)).json()["metadata"]["total"]
            assert expected and total == len(expected)
            a = rows[0]
            assert a["status"] == "OPEN" and a["verification"] == "PENDING" and a["times_detected"] == 1
            assert a["source"]["audit_id"] == audit_id and a["source"]["audit_available"] and a["source"]["finding_id"].startswith("F-")
            # Severity-first ordering.
            rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
            assert [rank[x["severity"]] for x in rows] == sorted(rank[x["severity"]] for x in rows)
            # Re-reading the audit, its findings, history, report and the Action Center never creates actions;
            # a second follow-up pass finds nothing to do.
            for path in (f"/audits/{audit_id}", f"/audits/{audit_id}/findings", "/audits", "/actions", "/actions/summary"):
                client.get(f"{API}{path}", headers=_auth_header(owner))
            assert _followups(client) == 0 and _count_rows(client, loc) == total
            summary = client.get(f"{API}/actions/summary", params={"location_id": loc}, headers=_auth_header(owner)).json()["data"]
            assert summary == {"open": total, "completed": 0, "dismissed": 0, "fixed": 0}
            # No Google values / evidence in the action payload.
            assert "evidence" not in a and "Skyra" not in str(rows)
    finally:
        _cleanup(loc)


def test_matching_is_by_check_id_and_verification_is_separate_from_owner_status():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            a1 = _audit(client, owner=owner, loc=loc, minutes_ago=50, findings=[
                F("PRF_001", "FAIL", finding_id="F-001"), F("PRF_002", "PARTIAL", finding_id="F-002"),
                F("PRF_003", "FAIL", severity="INFO"), F("PRF_004", "UNKNOWN"), F("PRF_005", "OBSERVED")])
            _followups(client)
            rows = {r["check_id"]: r for r in _actions(client, owner, location_id=loc)}
            assert set(rows) == {"PRF_001", "PRF_002"}  # INFO / UNKNOWN / OBSERVED raise nothing
            first = rows["PRF_001"]
            assert _patch(client, owner, first["id"], status="COMPLETED").json()["data"]["status"] == "COMPLETED"

            # Same CHECK under a new finding position and new title -> the same action, still detected.
            a2 = _audit(client, owner=owner, loc=loc, minutes_ago=40, findings=[
                F("PRF_001", "FAIL", finding_id="F-009", title="Renamed title"), F("PRF_002", "UNKNOWN")])
            _followups(client)
            rows = {r["check_id"]: r for r in _actions(client, owner, location_id=loc)}
            again = rows["PRF_001"]
            assert again["id"] == first["id"] and again["times_detected"] == 2 and again["title"] == "Renamed title"
            assert again["status"] == "COMPLETED" and again["verification"] == "STILL_DETECTED"  # owner said done; audit disagrees
            assert again["source"]["audit_id"] == a2 and again["source"]["finding_id"] == "F-009"
            assert again["source"]["first_audit_id"] == a1 and again["source"]["first_finding_id"] == "F-001"
            assert rows["PRF_002"]["times_detected"] == 1 and rows["PRF_002"]["verification"] == "PENDING"  # UNKNOWN: unchanged

            # A later PASS verifies it fixed; the action becomes read-only.
            a3 = _audit(client, owner=owner, loc=loc, minutes_ago=30, findings=[F("PRF_001", "PASS"), F("PRF_002", "NA")])
            _followups(client)
            fixed = client.get(f"{API}/actions/{first['id']}", headers=_auth_header(owner)).json()["data"]
            assert fixed["verification"] == "VERIFIED_FIXED" and fixed["verified_by_audit_id"] == a3
            r = _patch(client, owner, first["id"], status="OPEN")
            assert r.status_code == 409 and r.json()["errors"][0]["code"] == "ACTION_VERIFIED_FIXED"
            assert len(_actions(client, owner, location_id=loc, view="fixed")) == 2

            # An OLDER audit processed late never re-opens anything.
            _audit(client, owner=owner, loc=loc, minutes_ago=45, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            assert _actions(client, owner, location_id=loc, view="open") == []

            # The issue comes back later: a NEW action (new episode), the fixed one keeps its history.
            _audit(client, owner=owner, loc=loc, minutes_ago=20, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            live = _actions(client, owner, location_id=loc, view="open")
            assert len(live) == 1 and live[0]["id"] != first["id"] and live[0]["status"] == "OPEN"
    finally:
        _cleanup(loc)


def test_failed_audits_raise_nothing_and_followup_runs_once_under_concurrency():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=60, status="FAILED", findings=[], failure_reason="no_google_data")
            for i in range(4):
                _audit(client, owner=owner, loc=loc, minutes_ago=50 - i, findings=[F("PRF_001", "FAIL"), F(f"CAT_00{i}", "FAIL")])

            async def _race():
                return await asyncio.gather(*(gmb_audit_worker.run_followups(settings=SETTINGS) for _ in range(4)))

            done = client.portal.call(_race)
            assert sum(done) == 5  # every terminal audit followed up exactly once across 4 concurrent workers
            rows = _actions(client, owner, location_id=loc)
            assert sorted(r["check_id"] for r in rows) == ["CAT_000", "CAT_001", "CAT_002", "CAT_003", "PRF_001"]
            assert next(r for r in rows if r["check_id"] == "PRF_001")["times_detected"] == 4
            assert _count_rows(client, loc) == 5
    finally:
        _cleanup(loc)


# ======================================================================= owner status
def test_status_transitions_reasons_and_versions():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            aid = _actions(client, owner, location_id=loc)[0]["id"]

            r = _patch(client, owner, aid, status="IN_PROGRESS")
            assert r.status_code == 200 and r.json()["data"]["status"] == "IN_PROGRESS"
            v = r.json()["data"]["version"]
            assert _patch(client, owner, aid, status="IN_PROGRESS").json()["data"]["version"] == v  # idempotent
            done = _patch(client, owner, aid, status="COMPLETED").json()["data"]
            assert done["status"] == "COMPLETED" and done["completed_at"] and done["verification"] == "PENDING"
            bad = _patch(client, owner, aid, status="IN_PROGRESS")
            assert bad.status_code == 409 and bad.json()["errors"][0]["code"] == "INVALID_STATUS_TRANSITION"
            assert _patch(client, owner, aid, status="FIXED").status_code == 422
            assert _patch(client, owner, aid, status="OPEN", dismiss_reason="NOT_APPLICABLE").status_code == 422
            assert _patch(client, owner, aid, status="OPEN", user_id=str(uuid.uuid4())).status_code == 422  # no extra fields
            reopened = _patch(client, owner, aid, status="OPEN").json()["data"]
            assert reopened["status"] == "OPEN" and reopened["completed_at"] is None
            stale = _patch(client, owner, aid, status="DISMISSED", expected_version=reopened["version"] - 1)
            assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "VERSION_CONFLICT"
            assert _patch(client, owner, aid, status="DISMISSED", dismiss_reason="SOMETHING").status_code == 422
            dismissed = _patch(client, owner, aid, status="DISMISSED", dismiss_reason="NOT_APPLICABLE",
                               expected_version=reopened["version"]).json()["data"]
            assert dismissed["status"] == "DISMISSED" and dismissed["dismiss_reason"] == "NOT_APPLICABLE"
            assert len(_actions(client, owner, location_id=loc, view="dismissed")) == 1
            assert _actions(client, owner, location_id=loc, view="open") == []
            # A later detection does not un-dismiss it (no nagging), but is still tracked.
            _audit(client, owner=owner, loc=loc, minutes_ago=5, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            after = client.get(f"{API}/actions/{aid}", headers=_auth_header(owner)).json()["data"]
            assert after["status"] == "DISMISSED" and after["times_detected"] == 2
            assert client.get(f"{API}/actions", params={"view": "bogus"}, headers=_auth_header(owner)).status_code == 422
    finally:
        _cleanup(loc)


# ==================================================================== tenant isolation
def test_actions_are_invisible_and_immutable_to_other_tenants_and_after_a_location_moves():
    owner, intruder, g, g2 = uuid.uuid4(), uuid.uuid4(), _client(), _client()
    loc = _seed(owner, g)
    other_loc = _seed(intruder, g2)
    original_account: list = []
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            aid = _actions(client, owner, location_id=loc)[0]["id"]
            assert client.get(f"{API}/actions/{aid}", headers=_auth_header(intruder)).status_code == 404
            assert _patch(client, intruder, aid, status="DISMISSED").status_code == 404
            assert _actions(client, intruder) == [] and _actions(client, intruder, location_id=loc) == []
            assert client.get(f"{API}/actions/summary", params={"location_id": loc},
                              headers=_auth_header(intruder)).json()["data"]["open"] == 0
            # The location moves to the intruder's Google account: the old owner loses access too.
            async def _move():
                async with database.session_scope() as session:
                    target = await session.get(GmbLocation, uuid.UUID(other_loc))
                    original_account.append((await session.get(GmbLocation, uuid.UUID(loc))).gmb_account_id)
                    await session.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc))
                                          .values(gmb_account_id=target.gmb_account_id,
                                                  google_location_resource="accounts/99/locations/1"))

            client.portal.call(_move)
            assert client.get(f"{API}/actions/{aid}", headers=_auth_header(owner)).status_code == 404
            assert client.get(f"{API}/actions/{aid}", headers=_auth_header(intruder)).status_code == 404  # not theirs either
    finally:
        if original_account:  # move it back so each cleanup deletes its own account
            _sql(update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc))
                 .values(gmb_account_id=original_account[0], google_location_resource="accounts/12345/locations/67890"))
        _cleanup(loc)
        _cleanup(other_loc)


# =========================================================================== retention
def test_actions_never_outlive_their_latest_audit_result():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[F("PRF_001", "FAIL")])
            _followups(client)
            a = _actions(client, owner, location_id=loc)[0]
            audit = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]
            assert a["expires_at"] == audit["result_expires_at"]
            # The source audit expires (sweep deletes it): the action stays, traceable by check + finding id.
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(audit_id))
                    .values(result_expires_at=NOW - timedelta(seconds=1)))
            client.portal.call(lambda: gmb_audit_worker.run_retention(settings=SETTINGS))
            src = client.get(f"{API}/actions/{a['id']}", headers=_auth_header(owner)).json()["data"]["source"]
            assert src == {"audit_id": None, "finding_id": "F-001", "audit_available": False,
                           "first_audit_id": None, "first_finding_id": "F-001"}
            # The action's own window passes: hidden at once, deleted by the sweep.
            _sql_in(client, update(GmbAuditAction).where(GmbAuditAction.id == uuid.UUID(a["id"]))
                    .values(expires_at=NOW - timedelta(seconds=1)))
            assert client.get(f"{API}/actions/{a['id']}", headers=_auth_header(owner)).status_code == 404
            assert _actions(client, owner, location_id=loc) == []
            client.portal.call(lambda: gmb_audit_worker.run_retention(settings=SETTINGS))
            assert _count_rows(client, loc) == 0
    finally:
        _cleanup(loc)


def test_pagination_and_location_filter():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=10,
                   findings=[F(f"PRF_{i:03d}", "FAIL", finding_id=f"F-{i:03d}") for i in range(1, 8)])
            _followups(client)
            r = client.get(f"{API}/actions", params={"location_id": loc, "page": 2, "page_size": 3},
                           headers=_auth_header(owner)).json()
            assert r["metadata"]["total"] == 7 and r["metadata"]["page"] == 2 and len(r["data"]) == 3
            assert _actions(client, owner, location_id=str(uuid.uuid4())) == []
            assert client.get(f"{API}/actions", params={"page_size": 51}, headers=_auth_header(owner)).status_code == 422
    finally:
        _cleanup(loc)

