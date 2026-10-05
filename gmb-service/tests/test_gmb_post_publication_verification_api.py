"""GMB-12I-1: HTTP tests for `POST /gmb/posts/{id}/verify-publication` and
`POST /gmb/posts/{id}/mark-not-published` against the real app + real
Postgres/Redis, with Google faked through `deps.google_client` (same harness
as `test_gmb_post_publish_api.py`). The PUBLISH_UNKNOWN post is produced by a
real publish whose create times out."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.api.v1.posts import post_mark_not_published_rate_limit, post_verify_publication_rate_limit
from app.main import app
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.utils import utcnow
from tests.test_gmb_post_publish_api import (  # noqa: F401 - fixtures
    _auth_header,
    _generate_and_approve_via_http,
    _location_resource_for,
    _publish_api_env,
    _seed_enabled_location,
    fake_client,
)


@pytest.fixture(autouse=True)
def _no_rate_limits():
    for dep in (post_verify_publication_rate_limit, post_mark_not_published_rate_limit):
        app.dependency_overrides[dep] = lambda: None
    yield
    for dep in (post_verify_publication_rate_limit, post_mark_not_published_rate_limit):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def later(monkeypatch):
    """Simulates elapsed time for the verification module only (6 minutes: past the
    5-minute minimum age, still inside the 10-minute NOT_FOUND window). One
    TestClient block per test — a second block would run on another event loop."""
    from app.services import gmb_post_publication_verification as module

    monkeypatch.setattr(module, "utcnow", lambda: utcnow() + timedelta(minutes=6))


def _setup(fake_client):
    owner = uuid.uuid4()
    seeded = _seed_enabled_location(owner, fake_client)
    location = asyncio.run(_location_resource_for(seeded["location_id"]))
    fake_client.create_local_post_queue[location] = [ExternalServiceException("Google localPosts.create failed: timed out")]
    return owner, seeded, location


def _make_unknown(c, owner, seeded) -> str:
    post_id = _generate_and_approve_via_http(c, seeded["location_id"], owner)
    assert c.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner)).status_code == 502
    return post_id


def test_routes_require_authentication():
    pid = uuid.uuid4()
    with TestClient(app) as c:
        assert c.post(f"/api/v1/gmb/posts/{pid}/verify-publication").status_code == 401
        assert c.post(f"/api/v1/gmb/posts/{pid}/mark-not-published", json={"confirm": True}).status_code == 401


def test_not_found_then_mark_not_published_then_normal_retry(fake_client, later):
    owner, seeded, location = _setup(fake_client)
    fake_client.list_local_posts_queue[location] = [([], None)]
    with TestClient(app) as c:
        post_id = _make_unknown(c, owner, seeded)
        before = c.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]
        assert before["workflow_status"] == "PUBLISH_UNKNOWN" and before["publication_check"] is None

        resp = c.post(f"/api/v1/gmb/posts/{post_id}/verify-publication", headers=_auth_header(owner))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["outcome"] == "NOT_FOUND" and data["workflow_status"] == "PUBLISH_UNKNOWN"
        assert data["post"]["publication_check"]["can_mark_not_published"] is True

        got = c.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]
        assert got["publication_check"]["outcome"] == "NOT_FOUND" and got["publication_check"]["can_mark_not_published"] is True

        assert c.post(f"/api/v1/gmb/posts/{post_id}/mark-not-published", json={}, headers=_auth_header(owner)).status_code == 422
        refused = c.post(f"/api/v1/gmb/posts/{post_id}/mark-not-published", json={"confirm": False}, headers=_auth_header(owner))
        assert refused.status_code == 422 and refused.json()["errors"][0]["reason"] == "CONFIRMATION_REQUIRED"

        marked = c.post(f"/api/v1/gmb/posts/{post_id}/mark-not-published", json={"confirm": True}, headers=_auth_header(owner))
        assert marked.status_code == 200 and marked.json()["data"]["workflow_status"] == "PUBLISH_FAILED"

        retried = c.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner))
        assert retried.status_code == 200 and retried.json()["data"]["workflow_status"] == "PUBLISHED"
    assert fake_client.create_local_post_calls == 2  # the original timed-out attempt + the deliberate retry


def test_found_links_and_never_exposes_the_resource_id(fake_client, later):
    owner, seeded, location = _setup(fake_client)
    with TestClient(app) as c:
        post_id = _make_unknown(c, owner, seeded)
        approved = c.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]["approved_body"]
        # unique per run: these API tests commit, and a name linked by an earlier run is (correctly) excluded
        suffix = uuid.uuid4().hex[:10]
        name = f"{location}/localPosts/found-{suffix}"
        cand = {"name": name, "summary": approved, "state": "LIVE", "topicType": "STANDARD",
                "createTime": (utcnow() + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
        fake_client.list_local_posts_queue[location] = [([cand], None)]
        fake_client.get_local_post_queue[name] = [dict(cand)]
        resp = c.post(f"/api/v1/gmb/posts/{post_id}/verify-publication", headers=_auth_header(owner))
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["outcome"] == "FOUND_LINKED" and body["data"]["workflow_status"] == "PUBLISHED"
    assert body["data"]["post"]["can_unpublish_from_google"] is True  # 12H-1 actions now available
    assert "localPosts" not in resp.text and suffix not in resp.text
    assert fake_client.create_local_post_calls == 1


def test_errors_and_ownership(fake_client, later):
    owner, seeded, location = _setup(fake_client)
    with TestClient(app) as c:
        post_id = _make_unknown(c, owner, seeded)
        stranger = _auth_header(uuid.uuid4())
        assert c.post(f"/api/v1/gmb/posts/{post_id}/verify-publication", headers=stranger).status_code == 404
        assert c.post(f"/api/v1/gmb/posts/{post_id}/mark-not-published", json={"confirm": True}, headers=stranger).status_code == 404
        no_check = c.post(f"/api/v1/gmb/posts/{post_id}/mark-not-published", json={"confirm": True}, headers=_auth_header(owner))
        assert no_check.status_code == 409 and no_check.json()["errors"][0]["reason"] == "NO_RECENT_NOT_FOUND"
        fake_client.list_local_posts_queue[location] = [ExternalServiceException("unavailable")]
        failed = c.post(f"/api/v1/gmb/posts/{post_id}/verify-publication", headers=_auth_header(owner))
    assert failed.status_code == 200
    assert failed.json()["data"]["outcome"] == "FAILED" and failed.json()["data"]["reason"] == "GOOGLE_UNAVAILABLE"
    assert failed.json()["data"]["workflow_status"] == "PUBLISH_UNKNOWN"


def test_too_early_is_409(fake_client):
    owner, seeded, _location = _setup(fake_client)
    with TestClient(app) as c:  # no `later`: the attempt was a moment ago
        post_id = _make_unknown(c, owner, seeded)
        resp = c.post(f"/api/v1/gmb/posts/{post_id}/verify-publication", headers=_auth_header(owner))
    assert resp.status_code == 409 and resp.json()["errors"][0]["reason"] == "TOO_EARLY"
