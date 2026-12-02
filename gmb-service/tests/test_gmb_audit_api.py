"""GMB-AUDIT-1 HTTP tests against the real app + real Postgres/Redis: auth,
create (202, idempotent while running), status polling, findings, invalid or
foreign location, disconnected account, expired location, ownership isolation,
and the evidence/result boundary in responses."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text, update

import app.api.deps as deps
from app.api.v1.audits import audit_create_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_location import GmbLocation
from app.workers import gmb_audit_worker
from sendlo_shared.redis import RedisClient
from tests.audit_test_utils import raw_attributes, raw_categories, raw_media, raw_posts, raw_profile, raw_reviews
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_post_publish_api import _auth_header, _seed_enabled_location

API = "/api/v1/gmb"
RESOURCE = "accounts/12345/locations/67890"


def _client() -> FakeGoogleBusinessProfileClient:
    g = FakeGoogleBusinessProfileClient(google_user_id=f"google-{uuid.uuid4().hex[:8]}")
    g.audit_profile = raw_profile()
    g.categories_by_name = {c["name"]: c for c in raw_categories()}
    g.review_pages[RESOURCE] = [{"reviews": raw_reviews(12), "totalReviewCount": 12, "averageRating": 4.6}]
    g.audit_post_pages = [(raw_posts(4), None)]
    g.media_pages = [raw_media()]
    g.location_attributes, g.available_attributes = raw_attributes()
    return g


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[audit_create_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(audit_create_rate_limit, None)


def _seed(owner: uuid.UUID, g: FakeGoogleBusinessProfileClient) -> str:
    return _seed_enabled_location(owner, g)["location_id"]


async def remove_fix_rows_as_maintenance(session, location_id) -> None:
    """TEST-ONLY privileged teardown (GMB-AUTOFIX M2.5). The database refuses to delete PROTECTED fixes (unresolved
    W5, resolved, or with resolution history), their events and their history — also by a location cascade — so a
    test removes its location's fix rows the way only a superuser can: `session_replication_role = replica` (the
    disposable test container's role is one). That setting also switches off foreign-key cascades, so this deletes
    the three fix tables explicitly and must run in its OWN transaction, before the ordinary cleanup (whose cascades
    are needed for every other table). The application has no such switch."""
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    params = {"l": location_id}
    fixes = "SELECT id FROM gmb.gmb_audit_fixes WHERE gmb_location_id = :l"
    await session.execute(text(f"DELETE FROM gmb.gmb_audit_fix_resolutions WHERE fix_id IN ({fixes})"), params)
    await session.execute(text(f"DELETE FROM gmb.gmb_audit_fix_events WHERE fix_id IN ({fixes})"), params)
    await session.execute(text("DELETE FROM gmb.gmb_audit_fixes WHERE gmb_location_id = :l"), params)


def _cleanup(location_id: str):
    async def _impl():
        async with database.session_scope() as session:  # privileged, own transaction (M2.5 guards)
            await remove_fix_rows_as_maintenance(session, uuid.UUID(location_id))
        async with database.session_scope() as session:
            loc = await session.get(GmbLocation, uuid.UUID(location_id))
            account_id = loc.gmb_account_id if loc else None
            await session.execute(delete(GmbAudit).where(GmbAudit.gmb_location_id == uuid.UUID(location_id)))
            await session.execute(delete(GmbLocation).where(GmbLocation.id == uuid.UUID(location_id)))
            if account_id:
                await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))
        await database.dispose()

    asyncio.run(_impl())


def _sql(stmt):
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(stmt)
        await database.dispose()

    asyncio.run(_impl())


def _run_worker(client: TestClient, g, audit_id: str):
    """Runs the worker for one audit ON THE TEST CLIENT'S OWN EVENT LOOP (its
    portal): the app and the worker share the process-wide DB pool, which must
    never be used from two loops."""
    settings = get_settings().model_copy(update={"gmb_audit_ai_provider": "template"})

    async def _impl():
        return await gmb_audit_worker._run_one(uuid.UUID(audit_id), settings=settings, google=g)

    return client.portal.call(_impl)


def _sql_in(client: TestClient, stmt):
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(stmt)

    client.portal.call(_impl)


def test_requires_authentication():
    with TestClient(app) as client:
        assert client.post(f"{API}/audits", json={"location_id": str(uuid.uuid4())}).status_code == 401
        assert client.get(f"{API}/audits/{uuid.uuid4()}").status_code == 401


def test_create_poll_complete_and_read_findings():
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        with TestClient(app) as client:
            created = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert created.status_code == 202
            body = created.json()["data"]
            assert body["created"] is True and body["status"] == "QUEUED" and body["progress_pct"] == 0
            assert body["result"] is None and body["is_terminal"] is False
            audit_id = body["id"]

            again = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert again.status_code == 202
            assert again.json()["data"]["id"] == audit_id and again.json()["data"]["created"] is False

            assert _run_worker(client, g, audit_id) == "partial"

            status = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]
            assert status["status"] == "PARTIAL" and status["is_terminal"] and status["progress_pct"] == 100
            result = status["result"]
            assert result["overall_score"] is not None and result["confidence_label"] in ("HIGH", "MEDIUM", "LOW")
            assert result["domain_scores"]["PERFORMANCE"]["status"] == "INSUFFICIENT_DATA"
            assert result["source_status"]["PERFORMANCE"]["state"] == "UNAVAILABLE"
            assert status["business"]["name"] == "Skyra Beauty Parlour"
            assert status["analysis"]["executive_summary"] and status["analysis_source"] == "TEMPLATE"
            assert "Google Search or Maps" in status["disclaimer"]

            findings = client.get(f"{API}/audits/{audit_id}/findings", headers=_auth_header(owner)).json()["data"]
            assert findings["count"] > 90
            f = findings["findings"][0]
            for key in ("finding_id", "audit_id", "check_id", "rule_version", "outcome", "severity", "impact_area",
                        "current_state", "evidence", "recommendation", "confidence", "source", "sendlo_action", "created_at"):
                assert key in f, key
            posts_only = client.get(f"{API}/audits/{audit_id}/findings?domain=POSTS", headers=_auth_header(owner)).json()["data"]
            assert posts_only["count"] and all(x["impact_area"] == "POSTS" for x in posts_only["findings"])
            fails = client.get(f"{API}/audits/{audit_id}/findings?outcome=FAIL", headers=_auth_header(owner)).json()["data"]
            assert all(x["outcome"] == "FAIL" for x in fails["findings"])

            # A new audit can be started once the previous one finished.
            nxt = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert nxt.json()["data"]["created"] is True and nxt.json()["data"]["id"] != audit_id
    finally:
        _cleanup(location_id)


def test_expired_evidence_is_never_returned():
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner)).json()["data"]["id"]
            _run_worker(client, g, audit_id)
            _sql_in(client, update(GmbAudit).where(GmbAudit.id == uuid.UUID(audit_id)).values(
                evidence_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
            data = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]
            assert data["evidence_available"] is False and data["business"] is None and data["analysis"] is None
            assert data["result"]["overall_score"] is not None
            findings = client.get(f"{API}/audits/{audit_id}/findings", headers=_auth_header(owner)).json()["data"]["findings"]
            assert all(f["evidence"] is None for f in findings)
    finally:
        _cleanup(location_id)


def test_unknown_and_foreign_locations_are_404():
    owner, other, g = uuid.uuid4(), uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        with TestClient(app) as client:
            assert client.post(f"{API}/audits", json={"location_id": str(uuid.uuid4())}, headers=_auth_header(owner)).status_code == 404
            assert client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(other)).status_code == 404
    finally:
        _cleanup(location_id)


def test_audits_are_isolated_between_users():
    owner, other, g = uuid.uuid4(), uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner)).json()["data"]["id"]
            assert client.get(f"{API}/audits/{audit_id}", headers=_auth_header(other)).status_code == 404
            assert client.get(f"{API}/audits/{audit_id}/findings", headers=_auth_header(other)).status_code == 404
            assert client.get(f"{API}/audits/{uuid.uuid4()}", headers=_auth_header(owner)).status_code == 404
    finally:
        _cleanup(location_id)


def test_disconnected_account_is_409():
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        async def _disconnect():
            async with database.session_scope() as session:
                loc = await session.get(GmbLocation, uuid.UUID(location_id))
                await session.execute(update(GmbAccount).where(GmbAccount.id == loc.gmb_account_id).values(connected=False))
            await database.dispose()

        asyncio.run(_disconnect())
        with TestClient(app) as client:
            r = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert r.status_code == 409
            assert r.json()["errors"][0]["code"] == "ACCOUNT_DISCONNECTED"
    finally:
        _cleanup(location_id)


def test_expired_location_is_409():
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        _sql(update(GmbLocation).where(GmbLocation.id == uuid.UUID(location_id)).values(
            google_content_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        with TestClient(app) as client:
            r = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert r.status_code == 409
            assert r.json()["errors"][0]["code"] == "LOCATION_CONTENT_EXPIRED"
    finally:
        _cleanup(location_id)


def test_request_body_rejects_google_profile_fields():
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        with TestClient(app) as client:
            r = client.post(f"{API}/audits", json={"location_id": location_id, "business_name": "x"}, headers=_auth_header(owner))
            assert r.status_code == 422
            assert client.post(f"{API}/audits", json={}, headers=_auth_header(owner)).status_code == 422
    finally:
        _cleanup(location_id)


def test_disabled_location_can_still_be_audited():
    """Enabling a location opts it into Sendlo automation; an audit is a
    read-only report and works for any connected, discovered location."""
    owner, g = uuid.uuid4(), _client()
    location_id = _seed(owner, g)
    try:
        _sql(update(GmbLocation).where(GmbLocation.id == uuid.UUID(location_id)).values(enabled=False))
        with TestClient(app) as client:
            r = client.post(f"{API}/audits", json={"location_id": location_id}, headers=_auth_header(owner))
            assert r.status_code == 202 and r.json()["data"]["created"] is True
    finally:
        _cleanup(location_id)
