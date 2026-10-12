"""GMB-AUDIT-4: audit history + PDF reports, against the real app + real Postgres/Redis.

History: auth, newest-first ordering, pagination metadata, location/status filters, tenant isolation (other
users, foreign location filters, a location that moved to another account), result-retention guard, Google
name retention, stored values (never recalculated). PDF: auth, ownership, lifecycle (running/failed -> 409),
contents from the stored snapshot, honest missing/partial data, stale AI statements withheld under the current
rules, expired evidence, long reports, non-Latin text, rendering failure -> clean 500, no internal ids."""

from __future__ import annotations

import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import update

import app.api.v1.audits as audits_api
from app.main import app
from app.models.gmb_audit import GmbAudit
from app.models.gmb_location import GmbLocation
from tests.test_gmb_audit_api import API, _auth_header, _cleanup, _client, _env, _run_worker, _seed, _sql_in  # noqa: F401

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _report_env(_env):  # noqa: F811 - the imported pytest fixture
    app.dependency_overrides[audits_api.audit_report_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(audits_api.audit_report_rate_limit, None)


def _insert(client: TestClient, *, owner: uuid.UUID, location_id: str, status: str = "COMPLETED", minutes_ago: int = 0,
            **values) -> str:
    audit_id = uuid.uuid4()
    finished = status in ("COMPLETED", "PARTIAL", "FAILED")
    row = dict(id=audit_id, user_id=owner, gmb_location_id=uuid.UUID(location_id), status=status, engine_version="1.1.0",
               catalog_version="2026.10.2", created_at=NOW - timedelta(minutes=minutes_ago),
               completed_at=(NOW - timedelta(minutes=minutes_ago - 1)) if finished else None,
               result_expires_at=NOW + timedelta(days=30) if finished else None)
    if status in ("COMPLETED", "PARTIAL"):
        row.update(overall_score=77, overall_band="GOOD", risk_gate="NONE", coverage=0.9, confidence=0.85,
                   domain_scores={}, source_status={}, findings=[])
    row.update(values)

    async def _impl():
        from app.db.session import database

        async with database.session_scope() as session:
            session.add(GmbAudit(**row))

    client.portal.call(_impl)
    return str(audit_id)


def _history(client, owner, **params):
    r = client.get(f"{API}/audits", params=params, headers=_auth_header(owner))
    return r


def _pdf_text(content: bytes) -> tuple[str, int]:
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(p.extract_text() or "" for p in reader.pages), len(reader.pages)


# ============================================================================ history
def test_history_and_report_require_authentication():
    with TestClient(app) as client:
        assert client.get(f"{API}/audits").status_code == 401
        assert client.get(f"{API}/audits/{uuid.uuid4()}/report.pdf").status_code == 401


def test_history_is_newest_first_and_paginated():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            ids = [_insert(client, owner=owner, location_id=loc, minutes_ago=m) for m in (50, 40, 30, 20, 10)]
            p1 = _history(client, owner, page=1, page_size=2).json()
            assert [x["id"] for x in p1["data"]] == [ids[4], ids[3]]
            assert p1["metadata"]["total"] == 5 and p1["metadata"]["page"] == 1 and p1["metadata"]["page_size"] == 2
            p3 = _history(client, owner, page=3, page_size=2).json()
            assert [x["id"] for x in p3["data"]] == [ids[0]]
            assert _history(client, owner, page=4, page_size=2).json()["data"] == []
            assert _history(client, owner, page_size=51).status_code == 422
    finally:
        _cleanup(loc)


def test_history_filters_by_location_and_status():
    owner, g1, g2 = uuid.uuid4(), _client(), _client()
    loc1, loc2 = _seed(owner, g1), _seed(owner, g2)
    try:
        with TestClient(app) as client:
            a = _insert(client, owner=owner, location_id=loc1, minutes_ago=30)
            b = _insert(client, owner=owner, location_id=loc2, status="FAILED", minutes_ago=20, failure_reason="no_google_data")
            c = _insert(client, owner=owner, location_id=loc1, status="QUEUED", minutes_ago=10)
            assert [x["id"] for x in _history(client, owner, location_id=loc1).json()["data"]] == [c, a]
            failed = _history(client, owner, status="FAILED").json()["data"]
            assert [x["id"] for x in failed] == [b] and failed[0]["failure_reason"] == "no_google_data"
            assert failed[0]["report_available"] is False and failed[0]["overall_score"] is None
            queued = _history(client, owner, status="QUEUED").json()["data"]
            assert queued[0]["is_terminal"] is False and queued[0]["report_available"] is False
            bad = _history(client, owner, status="DONE")
            assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "INVALID_STATUS"
    finally:
        _cleanup(loc1)
        _cleanup(loc2)


def test_history_never_shows_another_tenants_audits():
    owner, intruder, g1, g2 = uuid.uuid4(), uuid.uuid4(), _client(), _client()
    loc, other_loc = _seed(owner, g1), _seed(intruder, g2)
    try:
        with TestClient(app) as client:
            mine = _insert(client, owner=owner, location_id=loc, minutes_ago=5)
            _insert(client, owner=intruder, location_id=other_loc, minutes_ago=5)
            # An audit row naming the owner but on a location that belongs to ANOTHER user's account (e.g. the
            # location moved): the ownership chain excludes it, exactly like GET /audits/{id}.
            moved = _insert(client, owner=owner, location_id=other_loc, minutes_ago=1)
            assert [x["id"] for x in _history(client, owner).json()["data"]] == [mine]
            assert _history(client, owner, location_id=other_loc).json()["data"] == []  # no existence signal
            assert client.get(f"{API}/audits/{moved}/report.pdf", headers=_auth_header(owner)).status_code == 404
            assert all(x["id"] != mine for x in _history(client, intruder).json()["data"])
    finally:
        _cleanup(loc)
        _cleanup(other_loc)


def test_history_hides_rows_past_result_retention_and_expired_names():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            _insert(client, owner=owner, location_id=loc, minutes_ago=20, result_expires_at=NOW - timedelta(minutes=1))
            fresh = _insert(client, owner=owner, location_id=loc, minutes_ago=10,
                            evidence={"business": {"name": "Evidence Name"}}, evidence_expires_at=NOW + timedelta(days=1))
            items = _history(client, owner).json()["data"]
            assert [x["id"] for x in items] == [fresh] and items[0]["location_name"] == "Evidence Name"
            # Evidence expired and the location's own Google Content expired too -> no name at all.
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(fresh)).values(evidence_expires_at=NOW - timedelta(minutes=1)))
            _sql_in(client, update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc)).values(google_content_expires_at=NOW - timedelta(minutes=1)))
            item = _history(client, owner).json()["data"][0]
            assert item["location_name"] is None and item["location_name_available"] is False
            assert item["evidence_available"] is False
    finally:
        _cleanup(loc)


def test_history_and_report_use_stored_values_never_recalculated():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            assert _run_worker(client, g, audit_id) == "partial"
            # Overwrite the stored headline values: the history and the PDF must show what is STORED.
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(audit_id)).values(overall_score=42, overall_band="POOR"))
            item = _history(client, owner).json()["data"][0]
            assert item["overall_score"] == 42 and item["overall_band"] == "POOR" and item["report_available"] is True
            pdf = client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner))
            text, _ = _pdf_text(pdf.content)
            assert "42" in text and "out of 100" in text and "Needs a lot of work" in text  # UX-2.1 label for POOR
    finally:
        _cleanup(loc)


# ================================================================================ PDF
def test_pdf_report_of_a_real_partial_audit():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            assert _run_worker(client, g, audit_id) == "partial"
            r = client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner))
            assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
            assert r.headers["content-disposition"].startswith('attachment; filename="sendlo-gmb-audit-')
            assert r.headers["cache-control"] == "no-store" and r.content.startswith(b"%PDF")
            text, pages = _pdf_text(r.content)
            assert "Google Business Profile health audit" in text and "Skyra Beauty Parlour" in text
            assert "Finished — some data wasn't available" in text
            # Partial collection is explained; Customer actions has "no data", never a 0 score.
            flat = " ".join(text.split())
            assert "This is the share of checks we could do" in flat
            assert "Customer actions" in text and "no data" in text and "Customer actions 0" not in flat
            assert "Some Google data wasn't available" in flat and "Not available" in flat
            assert "What to improve (" in text and "Next step:" in flat
            assert "Summary" in text and "Summary built from the audit's checks" in flat  # TEMPLATE narrative, labelled as such
            assert "does not measure where your business appears" in text.replace("\n", " ")
            # No internal ids / Google resource names.
            assert audit_id not in text and loc not in text and "accounts/12345" not in text and "locations/67890" not in text
            assert pages >= 2
    finally:
        _cleanup(loc)


def test_pdf_withholds_stored_statements_that_fail_current_rules():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            _run_worker(client, g, audit_id)
            stored = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]["analysis"]
            anchor = stored["executive_summary"][0]["finding_ids"]
            # An older, now-unsupported claim (AUDIT-3.4): year-on-year growth with no year-on-year finding.
            stored["executive_summary"] = stored["executive_summary"] + [
                {"text": "Year-on-year performance has improved.", "finding_ids": anchor}]
            stored["strengths"] = stored["strengths"] + [{"text": "Strength Alpha.", "finding_ids": [
                next(f["finding_id"] for f in client.get(f"{API}/audits/{audit_id}/findings?outcome=PASS",
                                                          headers=_auth_header(owner)).json()["data"]["findings"])]}] * 3
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(audit_id)).values(ai_analysis=stored, ai_status="AI"))
            text, _ = _pdf_text(client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner)).content)
            assert "Year-on-year performance has improved" not in text
            assert "did not meet Sendlo's current accuracy rules" in text.replace("\n", " ")
            # The stored row itself is untouched (historical record preserved).
            again = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]["analysis"]
            assert any("Year-on-year" in s["text"] for s in again["executive_summary"])
    finally:
        _cleanup(loc)


def test_pdf_after_evidence_expiry_keeps_the_result_and_says_what_is_gone():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            _run_worker(client, g, audit_id)
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(audit_id)).values(evidence_expires_at=NOW - timedelta(minutes=1)))
            _sql_in(client, update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc)).values(google_content_expires_at=NOW - timedelta(minutes=1)))
            r = client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner))
            text, _ = _pdf_text(r.content)
            flat = text.replace("\n", " ")
            assert r.status_code == 200 and "Skyra Beauty Parlour" not in text
            assert "Business name not available" in flat
            assert "written analysis is no longer available" in flat
            assert "The details behind this finding are no longer available" in flat
            assert "What to improve (" in text  # the result tier is still reported
    finally:
        _cleanup(loc)


def test_pdf_lifecycle_and_ownership_errors():
    owner, intruder, g = uuid.uuid4(), uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            running = _insert(client, owner=owner, location_id=loc, status="COLLECTING", minutes_ago=2)
            failed = _insert(client, owner=owner, location_id=loc, status="FAILED", minutes_ago=5, failure_reason="no_google_data")
            done = _insert(client, owner=owner, location_id=loc, minutes_ago=9)
            r = client.get(f"{API}/audits/{running}/report.pdf", headers=_auth_header(owner))
            assert r.status_code == 409 and r.json()["errors"][0]["code"] == "AUDIT_NOT_FINISHED"
            r = client.get(f"{API}/audits/{failed}/report.pdf", headers=_auth_header(owner))
            assert r.status_code == 409 and r.json()["errors"][0]["code"] == "REPORT_NOT_AVAILABLE"
            assert client.get(f"{API}/audits/{uuid.uuid4()}/report.pdf", headers=_auth_header(owner)).status_code == 404
            assert client.get(f"{API}/audits/{done}/report.pdf", headers=_auth_header(intruder)).status_code == 404
            assert client.get(f"{API}/audits/{done}/report.pdf", headers=_auth_header(owner)).status_code == 200
    finally:
        _cleanup(loc)


def test_pdf_long_report_and_non_latin_text():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    long = "This is a deliberately long recommendation that keeps going to test wrapping and page breaks. " * 6
    findings = [dict(finding_id=f"F-{i:03d}", check_id=f"PRF_{i:03d}", rule_version="1", outcome="FAIL", severity="MEDIUM",
                     impact_area="PROFILE", area="PROFILE", title=f"Check number {i} with a fairly long title for wrapping",
                     recommendation=long, confidence=1.0, source=["Google Business Profile"], sendlo_action=None,
                     created_at=NOW.isoformat()) for i in range(160)]
    try:
        with TestClient(app) as client:
            audit_id = _insert(client, owner=owner, location_id=loc, findings=findings,
                               evidence={"business": {"name": "स्काईरा Salon ₹"}, "findings": {}},
                               evidence_expires_at=NOW + timedelta(days=1), ai_analysis=None)
            r = client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner))
            assert r.status_code == 200
            text, pages = _pdf_text(r.content)
            assert pages >= 10 and "What to improve (160)" in text and "Check number 159" in text
            # Devanagari now has its own bundled face (see test_gmb_audit4_pdf_text.py): nothing is replaced.
            assert "Salon ₹" in text and "\ufffd" not in text and "can't display" not in text
    finally:
        _cleanup(loc)


def test_pdf_rendering_failure_is_a_clean_500(monkeypatch):
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)

    def boom(_content):
        raise RuntimeError("internal detail that must not leak")

    monkeypatch.setattr(audits_api, "build_audit_pdf", boom)
    try:
        with TestClient(app) as client:
            audit_id = _insert(client, owner=owner, location_id=loc)
            r = client.get(f"{API}/audits/{audit_id}/report.pdf", headers=_auth_header(owner))
            assert r.status_code == 500 and r.json()["errors"][0]["code"] == "REPORT_GENERATION_FAILED"
            assert "internal detail" not in r.text and "Traceback" not in r.text
    finally:
        _cleanup(loc)


def test_recheck_without_a_narrative_explains_why():
    from app.services.audit.report import recheck_narrative

    narrative, withheld, note, sections = recheck_narrative(None, None)  # type: ignore[arg-type]
    assert narrative is None and withheld == 0 and "no longer available" in note and sections == []
