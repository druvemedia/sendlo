"""GMB-12H-1: HTTP tests for `POST /gmb/posts/{id}/google-update` and
`DELETE /gmb/posts/{id}/google` against the real app + real Postgres/Redis,
with Google faked through `deps.google_client` (same harness as
`test_gmb_post_publish_api.py`)."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.api.v1.posts import post_google_unpublish_rate_limit, post_google_update_rate_limit
from app.main import app
from app.services.google_client import GooglePermissionDeniedError
from tests.test_gmb_post_publish_api import (  # noqa: F401 - fixtures
    _auth_header,
    _generate_and_approve_via_http,
    _publish_api_env,
    _seed_enabled_location,
    fake_client,
)

_UPDATE = {"title": "Winter hours", "body": "We now open at 8am on weekdays.", "cta_text": None}


@pytest.fixture(autouse=True)
def _lifecycle_rate_limits():
    app.dependency_overrides[post_google_update_rate_limit] = lambda: None
    app.dependency_overrides[post_google_unpublish_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(post_google_update_rate_limit, None)
    app.dependency_overrides.pop(post_google_unpublish_rate_limit, None)


def _published(client: TestClient, fake, owner) -> dict:
    seeded = _seed_enabled_location(owner, fake)
    post_id = _generate_and_approve_via_http(client, seeded["location_id"], owner)
    resp = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def test_routes_require_authentication():
    with TestClient(app) as c:
        assert c.post(f"/api/v1/gmb/posts/{uuid.uuid4()}/google-update", json=_UPDATE).status_code == 401
        assert c.delete(f"/api/v1/gmb/posts/{uuid.uuid4()}/google").status_code == 401


def test_published_post_exposes_eligibility_and_never_the_resource_id(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        data = _published(c, fake_client, owner)
    assert data["workflow_status"] == "PUBLISHED"
    assert data["can_update_on_google"] is True and data["can_unpublish_from_google"] is True
    assert data["google_updated_at"] is None and data["google_deleted_at"] is None
    assert "google_post_resource_id" not in data and "localPosts" not in str(data)


def test_google_update_over_http(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        post = _published(c, fake_client, owner)
        resp = c.post(f"/api/v1/gmb/posts/{post['id']}/google-update", json=_UPDATE, headers=_auth_header(owner))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["workflow_status"] == "PUBLISHED"
    assert data["approved_body"] == data["edited_body"] == _UPDATE["body"]
    assert data["google_updated_at"] is not None and data["can_update_on_google"] is True
    assert fake_client.create_local_post_calls == 1
    assert len(fake_client.patch_local_post_call_log) == 1


def test_google_update_rejects_unknown_fields(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        post = _published(c, fake_client, owner)
        resp = c.post(
            f"/api/v1/gmb/posts/{post['id']}/google-update",
            json={**_UPDATE, "google_post_resource_id": "accounts/1/locations/2/localPosts/evil"},
            headers=_auth_header(owner),
        )
    assert resp.status_code == 422 and fake_client.patch_local_post_call_log == []


def test_google_update_on_an_unpublished_draft_is_a_409_with_a_reason(fake_client):
    owner = uuid.uuid4()
    seeded = _seed_enabled_location(owner, fake_client)
    with TestClient(app) as c:
        post_id = _generate_and_approve_via_http(c, seeded["location_id"], owner)
        resp = c.post(f"/api/v1/gmb/posts/{post_id}/google-update", json=_UPDATE, headers=_auth_header(owner))
    assert resp.status_code == 409
    body = resp.json()
    assert body["success"] is False and body["errors"][0]["reason"] == "NOT_PUBLISHED"


def test_non_owner_gets_404_for_both_actions(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        post = _published(c, fake_client, owner)
        stranger = _auth_header(uuid.uuid4())
        assert c.post(f"/api/v1/gmb/posts/{post['id']}/google-update", json=_UPDATE, headers=stranger).status_code == 404
        assert c.delete(f"/api/v1/gmb/posts/{post['id']}/google", headers=stranger).status_code == 404
    assert fake_client.patch_local_post_call_log == [] and fake_client.delete_local_post_call_log == []


def test_unpublish_over_http_is_idempotent(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        post = _published(c, fake_client, owner)
        first = c.delete(f"/api/v1/gmb/posts/{post['id']}/google", headers=_auth_header(owner))
        second = c.delete(f"/api/v1/gmb/posts/{post['id']}/google", headers=_auth_header(owner))
        publish = c.post(f"/api/v1/gmb/posts/{post['id']}/publish", headers=_auth_header(owner))
    assert first.status_code == second.status_code == 200
    for resp in (first, second):
        data = resp.json()["data"]
        assert data["workflow_status"] == "UNPUBLISHED" and data["google_deleted_at"] is not None
        assert data["can_update_on_google"] is False and data["can_unpublish_from_google"] is False
    assert len(fake_client.delete_local_post_call_log) == 1
    assert publish.status_code == 409 and fake_client.create_local_post_calls == 1


def test_failed_unpublish_is_a_502_with_a_reason_and_leaves_the_post_published(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as c:
        post = _published(c, fake_client, owner)
        location_resource = fake_client.create_local_post_call_log[0][0]
        resource = f"{location_resource}/localPosts/fake-1"  # the fake's name for the first create
        fake_client.delete_local_post_queue[resource] = [GooglePermissionDeniedError("denied")]
        resp = c.delete(f"/api/v1/gmb/posts/{post['id']}/google", headers=_auth_header(owner))
        after = c.get(f"/api/v1/gmb/posts/{post['id']}", headers=_auth_header(owner)).json()["data"]
    assert resp.status_code == 502
    assert resp.json()["errors"][0]["reason"] == "GOOGLE_PERMISSION_DENIED"
    assert after["workflow_status"] == "PUBLISHED" and after["can_unpublish_from_google"] is True
