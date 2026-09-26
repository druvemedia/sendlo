"""GMB-10F HTTP tests: schedule / reschedule / cancel, the additive `schedule`
field on the post responses, and the edit / publish-now interactions — against
the real app + real Postgres/Redis (same posture as `test_gmb_post_publish_api`;
Google is the fake client, the AI text generator a fixed fake)."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.api.v1.posts import (
    post_approve_rate_limit,
    post_edit_rate_limit,
    post_generate_rate_limit,
    post_publish_rate_limit,
    post_reschedule_rate_limit,
    post_schedule_cancel_rate_limit,
    post_schedule_rate_limit,
)
from app.core.config import get_settings
from app.main import app
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.schedule_test_utils import local_in
from tests.test_gmb_post_publish_api import (
    _FixedTextGenerator,
    _auth_header,
    _generate_and_approve_via_http,
    _seed_enabled_location,
)

_LIMITS = (
    post_generate_rate_limit, post_edit_rate_limit, post_approve_rate_limit, post_publish_rate_limit,
    post_schedule_rate_limit, post_reschedule_rate_limit, post_schedule_cancel_rate_limit,
)
_PUBLIC_KEYS = {
    "id", "post_id", "status", "scheduled_for", "time_zone", "scheduled_for_local", "version", "created_at",
    "cancelled_at", "published_at", "failure_reason", "failure_message", "utc_offset",
}


@pytest.fixture
def fake_client() -> FakeGoogleBusinessProfileClient:
    return FakeGoogleBusinessProfileClient()


@pytest.fixture(autouse=True)
def _env(monkeypatch, fake_client):
    async def _gen(settings):  # noqa: ARG001
        return _FixedTextGenerator()

    monkeypatch.setattr(deps, "get_post_generator", _gen)
    monkeypatch.setattr(deps, "google_client", fake_client)
    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    for dep in _LIMITS:
        app.dependency_overrides[dep] = lambda: None
    yield
    for dep in _LIMITS:
        app.dependency_overrides.pop(dep, None)


def _approved(client, fake_client, owner_id):
    seeded = _seed_enabled_location(owner_id, fake_client)
    return _generate_and_approve_via_http(client, seeded["location_id"], owner_id), seeded["location_id"]


def _body(hours=2, tz="UTC", **extra):
    return {"scheduled_for_local": local_in(hours, tz=tz), "time_zone": tz, **extra}


def _schedule(client, owner_id, post_id, **kw):
    return client.post(f"/api/v1/gmb/posts/{post_id}/schedule", json=_body(**kw), headers=_auth_header(owner_id))


# ------------------------------------------------------------------ auth / scoping
@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_schedule_endpoints_require_authentication(method):
    with TestClient(app) as client:
        kwargs = {} if method == "delete" else {"json": {**_body(), "version": 1}}
        resp = getattr(client, method)(f"/api/v1/gmb/posts/{uuid.uuid4()}/schedule", **kwargs)
    assert resp.status_code == 401


def test_other_users_get_404_on_every_schedule_endpoint(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        assert _schedule(client, owner, post_id).status_code == 200
        stranger = _auth_header(uuid.uuid4())
        assert client.post(f"/api/v1/gmb/posts/{post_id}/schedule", json=_body(), headers=stranger).status_code == 404
        assert client.put(f"/api/v1/gmb/posts/{post_id}/schedule", json={**_body(), "version": 1}, headers=stranger).status_code == 404
        assert client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=stranger).status_code == 404
        assert client.get(f"/api/v1/gmb/posts/{post_id}", headers=stranger).status_code == 404


# ------------------------------------------------------------------- create
def test_schedule_creates_and_exposes_only_the_public_fields(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        resp = _schedule(client, owner, post_id, hours=3, tz="Asia/Kolkata")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True and set(body["data"]) == _PUBLIC_KEYS
    data = body["data"]
    assert data["status"] == "SCHEDULED" and data["version"] == 1 and data["post_id"] == post_id
    assert data["time_zone"] == "Asia/Kolkata" and data["utc_offset"] == "+05:30"
    assert data["scheduled_for_local"] == local_in(3, tz="Asia/Kolkata") and data["scheduled_for"].endswith(("Z", "+00:00"))
    for leak in ("claim_token", "attempt_count", "image_object_key", "expects_image", "created_by_user_id", "gmb_location_id"):
        assert leak not in data


def test_scheduling_never_implies_approval_or_changes_the_post(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        _schedule(client, owner, post_id)
        post = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]
    assert post["workflow_status"] == "APPROVED" and post["schedule"]["status"] == "SCHEDULED"


def test_only_approved_posts_can_be_scheduled_over_http(fake_client):
    owner = uuid.uuid4()
    seeded = _seed_enabled_location(owner, fake_client)
    with TestClient(app) as client:
        gen = client.post(f"/api/v1/gmb/locations/{seeded['location_id']}/posts/generate", json={"post_type": "UPDATE"}, headers=_auth_header(owner))
        post_id = gen.json()["data"]["id"]  # GENERATED
        assert _schedule(client, owner, post_id).status_code == 409
        client.put(f"/api/v1/gmb/posts/{post_id}", json={"body": "My own carefully written post."}, headers=_auth_header(owner))  # EDITED
        assert _schedule(client, owner, post_id).status_code == 409


def test_a_published_post_cannot_be_scheduled(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        assert client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner)).status_code == 200
        assert _schedule(client, owner, post_id).status_code == 409


@pytest.mark.parametrize(
    "payload",
    [
        {"scheduled_for_local": "2026-10-05T14:30", "time_zone": "+05:30"},
        {"scheduled_for_local": "2026-10-05T14:30", "time_zone": "Mars/Olympus"},
        {"scheduled_for_local": "2026-10-05 14:30", "time_zone": "UTC"},
        {"scheduled_for_local": "2026-10-05T14:30:00Z", "time_zone": "UTC"},
        {"time_zone": "UTC"},
        {"scheduled_for_local": "2020-01-01T10:00", "time_zone": "UTC"},          # past
        {"scheduled_for_local": None, "time_zone": "UTC"},
    ],
)
def test_invalid_schedule_requests_are_422(fake_client, payload):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/schedule", json=payload, headers=_auth_header(owner))
    assert resp.status_code == 422


@pytest.mark.parametrize("hours", [0.05, 24 * 31])
def test_lead_time_and_maximum_window_are_enforced(fake_client, hours):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        assert _schedule(client, owner, post_id, hours=hours).status_code == 422


def test_a_location_id_in_the_body_is_rejected_the_location_comes_from_the_post(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, location_id = _approved(client, fake_client, owner)
        resp = client.post(
            f"/api/v1/gmb/posts/{post_id}/schedule", json=_body(gmb_location_id=location_id, location_id=location_id), headers=_auth_header(owner)
        )
    assert resp.status_code == 422


def test_time_zone_defaults_from_the_location_context(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, location_id = _approved(client, fake_client, owner)
        no_zone = {"scheduled_for_local": local_in(2)}
        assert client.post(f"/api/v1/gmb/posts/{post_id}/schedule", json=no_zone, headers=_auth_header(owner)).status_code == 422  # no default yet
        assert client.put(f"/api/v1/gmb/locations/{location_id}/context", json={"time_zone": "Asia/Kolkata"}, headers=_auth_header(owner)).status_code == 200
        ctx = client.get(f"/api/v1/gmb/locations/{location_id}/context", headers=_auth_header(owner)).json()["data"]
        assert ctx["time_zone"] == "Asia/Kolkata"
        resp = client.post(f"/api/v1/gmb/posts/{post_id}/schedule", json={"scheduled_for_local": local_in(2, tz="Asia/Kolkata")}, headers=_auth_header(owner))
        assert resp.status_code == 200 and resp.json()["data"]["time_zone"] == "Asia/Kolkata"
        # changing the default later never moves the existing schedule
        client.put(f"/api/v1/gmb/locations/{location_id}/context", json={"time_zone": "America/New_York"}, headers=_auth_header(owner))
        again = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]["schedule"]
    assert again["time_zone"] == "Asia/Kolkata"


def test_context_rejects_a_non_iana_time_zone(fake_client):
    owner = uuid.uuid4()
    seeded = _seed_enabled_location(owner, fake_client)
    with TestClient(app) as client:
        for bad in ("+05:30", "IST", "nope/zone"):
            r = client.put(f"/api/v1/gmb/locations/{seeded['location_id']}/context", json={"time_zone": bad}, headers=_auth_header(owner))
            assert r.status_code == 422


def test_second_schedule_for_the_same_post_is_a_409(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        assert _schedule(client, owner, post_id).status_code == 200
        assert _schedule(client, owner, post_id, hours=3).status_code == 409


# --------------------------------------------------------------- reschedule / cancel
def test_reschedule_bumps_the_version_and_stale_versions_are_409(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        first = _schedule(client, owner, post_id).json()["data"]
        put = lambda version, hours: client.put(  # noqa: E731
            f"/api/v1/gmb/posts/{post_id}/schedule", json={**_body(hours=hours), "version": version}, headers=_auth_header(owner)
        )
        ok = put(first["version"], 5)
        stale = put(first["version"], 6)
        missing = client.put(f"/api/v1/gmb/posts/{post_id}/schedule", json=_body(), headers=_auth_header(owner))
    assert ok.status_code == 200 and ok.json()["data"]["id"] == first["id"] and ok.json()["data"]["version"] == first["version"] + 1
    assert stale.status_code == 409 and missing.status_code == 422


def test_cancel_is_idempotent_and_the_post_stays_approved(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        _schedule(client, owner, post_id)
        first = client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=_auth_header(owner))
        again = client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=_auth_header(owner))
        post = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]
        # cancelled -> effectively unscheduled -> can be scheduled again
        rescheduled = _schedule(client, owner, post_id, hours=3)
    assert first.status_code == again.status_code == 200
    assert first.json()["data"]["status"] == again.json()["data"]["status"] == "CANCELLED" and first.json()["data"]["cancelled_at"]
    assert post["schedule"] is None and post["workflow_status"] == "APPROVED"
    assert rescheduled.status_code == 200 and rescheduled.json()["data"]["id"] != first.json()["data"]["id"]


def test_cancel_without_a_schedule_is_404(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        assert client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=_auth_header(owner)).status_code == 404


# ------------------------------------------------------- edit / publish-now / reads
def test_editing_a_scheduled_post_cancels_the_schedule_and_requires_reapproval(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        sched = _schedule(client, owner, post_id).json()["data"]
        edit = client.put(f"/api/v1/gmb/posts/{post_id}", json={"body": "A freshly edited post body."}, headers=_auth_header(owner))
        cancelled = client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=_auth_header(owner))
        reschedule_now = _schedule(client, owner, post_id)  # EDITED -> not approved
        approved = client.post(f"/api/v1/gmb/posts/{post_id}/approve", headers=_auth_header(owner))
        fresh = _schedule(client, owner, post_id, hours=4)
    assert edit.status_code == 200 and edit.json()["data"]["workflow_status"] == "EDITED" and edit.json()["data"]["schedule"] is None
    assert cancelled.json()["data"]["id"] == sched["id"] and cancelled.json()["data"]["failure_reason"] == "POST_EDITED"
    assert reschedule_now.status_code == 409 and approved.status_code == 200
    assert fresh.status_code == 200 and fresh.json()["data"]["id"] != sched["id"]


def test_publish_now_supersedes_the_schedule(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        sched = _schedule(client, owner, post_id).json()["data"]
        pub = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner))
        cancel = client.delete(f"/api/v1/gmb/posts/{post_id}/schedule", headers=_auth_header(owner))
    assert pub.status_code == 200 and pub.json()["data"]["workflow_status"] == "PUBLISHED" and pub.json()["data"]["schedule"] is None
    assert fake_client.create_local_post_calls == 1
    assert cancel.json()["data"]["id"] == sched["id"] and cancel.json()["data"]["failure_reason"] == "SUPERSEDED"


def test_unscheduled_post_publishes_immediately_and_has_a_null_schedule(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _ = _approved(client, fake_client, owner)
        got = client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]
        pub = client.post(f"/api/v1/gmb/posts/{post_id}/publish", headers=_auth_header(owner))
    assert got["schedule"] is None
    assert pub.status_code == 200 and pub.json()["data"]["workflow_status"] == "PUBLISHED" and fake_client.create_local_post_calls == 1
    assert "scheduledTime" not in fake_client.create_local_post_call_log[0][1]


def test_list_and_generate_carry_the_additive_schedule_field(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, location_id = _approved(client, fake_client, owner)
        gen = client.post(f"/api/v1/gmb/locations/{location_id}/posts/generate", json={"post_type": "UPDATE"}, headers=_auth_header(owner))
        _schedule(client, owner, post_id)
        listed = client.get(f"/api/v1/gmb/locations/{location_id}/posts", headers=_auth_header(owner)).json()["data"]
    by_id = {p["id"]: p for p in listed}
    assert by_id[post_id]["schedule"]["status"] == "SCHEDULED"
    assert by_id[gen.json()["data"]["id"]]["schedule"] is None
    assert gen.json()["data"].get("schedule") is None


def test_schedule_writes_have_their_own_rate_limit_scopes():
    import inspect

    from app.api.v1 import posts

    src = inspect.getsource(posts)
    for dep in ("post_schedule_rate_limit", "post_reschedule_rate_limit", "post_schedule_cancel_rate_limit"):
        assert f"dependencies=[Depends({dep})]" in src
    assert 'scope="gmb-post-schedule"' in src and 'scope="gmb-post-reschedule"' in src and 'scope="gmb-post-schedule-cancel"' in src
