"""GMB-12H-2: HTTP tests for `/gmb/locations/{id}/automation/posts*` against the
real app + real Postgres/Redis (same harness as `test_gmb_post_publish_api.py`).
Also proves the existing reply-automation response is unchanged."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.v1.post_automation import (
    post_consent_grant_rate_limit,
    post_consent_revoke_rate_limit,
    post_mode_rate_limit,
)
from app.main import app
from app.schemas.post_automation import POST_CONSENT_TEXT_VERSION
from tests.test_gmb_post_publish_api import (  # noqa: F401 - fixtures
    _auth_header,
    _publish_api_env,
    _seed_enabled_location,
    fake_client,
)


@pytest.fixture(autouse=True)
def _no_rate_limits():
    deps = (post_consent_grant_rate_limit, post_consent_revoke_rate_limit, post_mode_rate_limit)
    for d in deps:
        app.dependency_overrides[d] = lambda: None
    yield
    for d in deps:
        app.dependency_overrides.pop(d, None)


def _base(loc_id: str) -> str:
    return f"/api/v1/gmb/locations/{loc_id}/automation/posts"


def _grant(c, owner, loc_id, version=POST_CONSENT_TEXT_VERSION):
    return c.post(f"{_base(loc_id)}/consent", json={"consent_text_version": version}, headers=_auth_header(owner))


def test_routes_require_authentication():
    loc = uuid.uuid4()
    with TestClient(app) as c:
        assert c.get(_base(loc)).status_code == 401
        assert c.put(_base(loc), json={"post_mode": "AUTO_SERIES"}).status_code == 401
        assert c.post(f"{_base(loc)}/consent", json={"consent_text_version": "x"}).status_code == 401
        assert c.post(f"{_base(loc)}/consent/revoke").status_code == 401


def test_default_state_is_manual_and_feature_off(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as c:
        data = c.get(_base(loc), headers=_auth_header(owner)).json()["data"]
    assert data["post_mode"] == "APPROVAL_REQUIRED" and data["effective_post_mode"] == "APPROVAL_REQUIRED"
    assert data["feature_enabled"] is False and data["post_automation_consent"] is None
    assert data["current_post_consent_text_version"] == POST_CONSENT_TEXT_VERSION


def test_grant_revoke_lifecycle_and_deterministic_errors(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as c:
        assert c.put(_base(loc), json={"post_mode": "AUTO_SERIES"}, headers=_auth_header(owner)).status_code == 409
        assert _grant(c, owner, loc, version="stale").status_code == 422
        granted = _grant(c, owner, loc)
        assert granted.status_code == 200, granted.text
        data = granted.json()["data"]
        assert data["post_mode"] == "AUTO_SERIES"
        assert data["effective_post_mode"] == "APPROVAL_REQUIRED"  # the global flag is off by default
        assert set(data["post_automation_consent"]) == {
            "granted_at", "granted_by_user_id", "consent_text_version", "revoked_at", "revoked_by_user_id"
        }
        assert _grant(c, owner, loc).status_code == 409  # duplicate active consent
        assert c.put(_base(loc), json={"post_mode": "BOGUS"}, headers=_auth_header(owner)).status_code == 422
        revoked = c.post(f"{_base(loc)}/consent/revoke", headers=_auth_header(owner))
        assert revoked.status_code == 200
        assert revoked.json()["data"]["post_mode"] == "APPROVAL_REQUIRED"
        assert c.post(f"{_base(loc)}/consent/revoke", headers=_auth_header(owner)).status_code == 404


def test_another_users_location_is_404_everywhere(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    stranger = _auth_header(uuid.uuid4())
    with TestClient(app) as c:
        assert c.get(_base(loc), headers=stranger).status_code == 404
        assert c.put(_base(loc), json={"post_mode": "APPROVAL_REQUIRED"}, headers=stranger).status_code == 404
        assert c.post(f"{_base(loc)}/consent", json={"consent_text_version": POST_CONSENT_TEXT_VERSION}, headers=stranger).status_code == 404
        assert c.post(f"{_base(loc)}/consent/revoke", headers=stranger).status_code == 404


def test_extra_fields_are_rejected(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as c:
        resp = c.post(f"{_base(loc)}/consent", json={"consent_text_version": POST_CONSENT_TEXT_VERSION, "granted_by_user_id": str(uuid.uuid4())},
                      headers=_auth_header(owner))
    assert resp.status_code == 422


def test_reply_automation_response_is_unchanged_by_post_consent(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as c:
        before = c.get(f"/api/v1/gmb/locations/{loc}/automation", headers=_auth_header(owner)).json()["data"]
        _grant(c, owner, loc)
        after = c.get(f"/api/v1/gmb/locations/{loc}/automation", headers=_auth_header(owner)).json()["data"]
    assert set(before) == set(after) == {
        "gmb_location_id", "status", "auto_reply_min_rating", "auto_reply_max_rating", "reply_mode",
        "automation_consent", "current_consent_text_version",
    }
    assert after["reply_mode"] == before["reply_mode"] == "APPROVAL_REQUIRED" and after["automation_consent"] is None
